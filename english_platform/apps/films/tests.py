from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from unittest.mock import MagicMock, patch
from django.test import SimpleTestCase
import yt_dlp

from apps.films.dataclasses import DownloadConfig, DownloadResult, SubtitleConfig
from apps.films.services import YtDlpDownloader

from apps.films.subtitle_parser import (
    SentenceSplitter,
    SubtitleEntry,
    SubtitleGrouper,
    clean_subtitle_text,
    load_bilingual_subtitles,
    parse_srt,
    parse_timestamp,
)


class SubtitleParserTests(SimpleTestCase):
    def test_parse_timestamp_three_parts(self) -> None:
        self.assertEqual(parse_timestamp("01:02:03,456"), 3723.456)
        self.assertEqual(parse_timestamp("00:00:05.500"), 5.5)

    def test_parse_timestamp_two_parts(self) -> None:
        self.assertEqual(parse_timestamp("01:30,000"), 90.0)

    def test_clean_subtitle_text(self) -> None:
        raw: str = "<font color='red'>Hello &amp; <b>World</b></font>\nsecond line"
        cleaned: str = clean_subtitle_text(raw)
        self.assertEqual(cleaned, "Hello & World second line")

    def test_parse_srt_empty_or_missing(self) -> None:
        self.assertEqual(parse_srt(Path("non_existent_file.srt")), [])

    def test_parse_srt_success(self) -> None:
        content: str = (
            "1\n"
            "00:00:01,000 --> 00:00:03,000\n"
            "First line\n\n"
            "2\n"
            "00:00:03,500 --> 00:00:05,000\n"
            "Second line\n"
        )
        with NamedTemporaryFile(
            mode="w", suffix=".srt", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)

        try:
            entries: list[SubtitleEntry] = parse_srt(tmp_path)
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0].index, 1)
            self.assertEqual(entries[0].start_seconds, 1.0)
            self.assertEqual(entries[0].end_seconds, 3.0)
            self.assertEqual(entries[0].text, "First line")
            self.assertEqual(entries[1].text, "Second line")
        finally:
            tmp_path.unlink(missing_ok=True)


class SentenceSplitterTests(SimpleTestCase):
    def test_split_empty(self) -> None:
        splitter = SentenceSplitter()
        self.assertEqual(splitter.split([]), [])

    def test_split_no_boundary(self) -> None:
        splitter = SentenceSplitter()
        entry = SubtitleEntry(
            index=1, start_seconds=1.0, end_seconds=3.0, text="No boundary here"
        )
        result: list[SubtitleEntry] = splitter.split([entry])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].text, "No boundary here")

    def test_split_mid_cue(self) -> None:
        splitter = SentenceSplitter()
        entry = SubtitleEntry(
            index=1,
            start_seconds=0.0,
            end_seconds=4.0,
            text="First sentence. Second sentence here",
        )
        parts: list[SubtitleEntry] = splitter.split([entry])
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].text, "First sentence.")
        self.assertEqual(parts[1].text, "Second sentence here")
        self.assertEqual(parts[0].start_seconds, 0.0)
        self.assertGreater(parts[1].start_seconds, 0.0)
        self.assertEqual(parts[1].end_seconds, 4.0)


class SubtitleGrouperTests(SimpleTestCase):
    def test_group_empty(self) -> None:
        grouper = SubtitleGrouper()
        self.assertEqual(grouper.group([]), [])

    def test_group_single_entry(self) -> None:
        grouper = SubtitleGrouper()
        entry = SubtitleEntry(
            index=1, start_seconds=1.0, end_seconds=3.0, text="Only entry."
        )
        grouped: list[SubtitleEntry] = grouper.group([entry])
        self.assertEqual(len(grouped), 1)
        self.assertEqual(grouped[0].text, "Only entry.")
        self.assertEqual(grouped[0].start_seconds, 1.0)
        self.assertEqual(grouped[0].end_seconds, 3.0)

    def test_group_combines_short_entries(self) -> None:
        grouper = SubtitleGrouper(target_words=10, max_words=15)
        entries: list[SubtitleEntry] = [
            SubtitleEntry(
                index=1,
                start_seconds=0.0,
                end_seconds=2.0,
                text="Today I want to",
            ),
            SubtitleEntry(
                index=2,
                start_seconds=1.5,
                end_seconds=4.0,
                text="show you a pattern",
            ),
            SubtitleEntry(
                index=3,
                start_seconds=3.5,
                end_seconds=6.0,
                text="that works very well.",
            ),
        ]
        grouped: list[SubtitleEntry] = grouper.group(entries)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(
            grouped[0].text,
            "Today I want to show you a pattern that works very well.",
        )
        self.assertEqual(grouped[0].start_seconds, 0.0)
        self.assertEqual(grouped[0].end_seconds, 6.0)

    def test_group_breaks_on_pause(self) -> None:
        grouper = SubtitleGrouper(pause_threshold=2.0)
        entries: list[SubtitleEntry] = [
            SubtitleEntry(
                index=1, start_seconds=1.0, end_seconds=2.5, text="First phrase"
            ),
            SubtitleEntry(
                index=2,
                start_seconds=5.0,
                end_seconds=6.5,
                text="Second phrase after silence",
            ),
        ]
        grouped: list[SubtitleEntry] = grouper.group(entries)
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0].text, "First phrase")
        self.assertEqual(grouped[0].end_seconds, 2.5)
        self.assertEqual(grouped[1].text, "Second phrase after silence")
        self.assertEqual(grouped[1].start_seconds, 5.0)

    def test_group_breaks_on_max_words(self) -> None:
        grouper = SubtitleGrouper(max_words=6)
        entries: list[SubtitleEntry] = [
            SubtitleEntry(
                index=1, start_seconds=0.0, end_seconds=2.0, text="One two three four"
            ),
            SubtitleEntry(
                index=2, start_seconds=1.5, end_seconds=3.5, text="five six seven eight"
            ),
        ]
        grouped: list[SubtitleEntry] = grouper.group(entries)
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0].text, "One two three four")
        self.assertEqual(grouped[1].text, "five six seven eight")

    def test_group_preserves_sentence_integrity_with_mid_cue_split(self) -> None:
        grouper = SubtitleGrouper(target_words=4, max_words=8)
        entries: list[SubtitleEntry] = [
            SubtitleEntry(
                index=1,
                start_seconds=0.0,
                end_seconds=3.0,
                text="This is first sentence. Now here starts",
            ),
            SubtitleEntry(
                index=2,
                start_seconds=3.0,
                end_seconds=6.0,
                text="the second sentence properly.",
            ),
        ]
        grouped: list[SubtitleEntry] = grouper.group(entries)
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0].text, "This is first sentence.")
        self.assertEqual(
            grouped[1].text, "Now here starts the second sentence properly."
        )

    def test_group_does_not_break_sentence_midway(self) -> None:
        grouper = SubtitleGrouper(target_words=6, max_words=10, hard_max_words=20)
        entries: list[SubtitleEntry] = [
            SubtitleEntry(
                index=1,
                start_seconds=0.0,
                end_seconds=2.0,
                text="One two three four",
            ),
            SubtitleEntry(
                index=2,
                start_seconds=2.0,
                end_seconds=4.0,
                text="five six seven eight",
            ),
            SubtitleEntry(
                index=3,
                start_seconds=4.0,
                end_seconds=6.0,
                text="nine ten finished.",
            ),
        ]
        grouped: list[SubtitleEntry] = grouper.group(entries)
        self.assertEqual(len(grouped), 1)
        self.assertEqual(
            grouped[0].text,
            "One two three four five six seven eight nine ten finished.",
        )

    def test_load_bilingual_subtitles(self) -> None:
        en_content: str = (
            "1\n00:00:00,000 --> 00:00:02,000\nHello world\n\n"
            "2\n00:00:01,500 --> 00:00:04,000\nwelcome here\n"
        )
        ru_content: str = (
            "1\n00:00:00,000 --> 00:00:02,000\nПривет мир\n\n"
            "2\n00:00:01,500 --> 00:00:04,000\nдобро пожаловать сюда\n"
        )
        with NamedTemporaryFile(
            mode="w", suffix=".en.srt", delete=False, encoding="utf-8"
        ) as en_f:
            en_f.write(en_content)
            en_path = Path(en_f.name)

        with NamedTemporaryFile(
            mode="w", suffix=".ru.srt", delete=False, encoding="utf-8"
        ) as ru_f:
            ru_f.write(ru_content)
            ru_path = Path(ru_f.name)

        try:
            result = load_bilingual_subtitles(en_path, ru_path)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["en"], "Hello world welcome here")
            self.assertIn("Привет мир", str(result[0]["ru"]))
        finally:
            en_path.unlink(missing_ok=True)
            ru_path.unlink(missing_ok=True)


class YtDlpDownloaderTests(SimpleTestCase):
    def test_build_options_omits_player_client_and_ignoreerrors(self) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            config = DownloadConfig(output_dir=Path(tmp_dir))
            opts = downloader._build_options(config, use_cookies=False)

        self.assertNotIn("ignoreerrors", opts)
        extractor_args = opts.get("extractor_args", {})
        self.assertNotIn("youtube", extractor_args)

    def test_download_retries_without_cookies_on_auth_error(self) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            config = DownloadConfig(output_dir=Path(tmp_dir))
            auth_fail = DownloadResult(
                title="",
                filepath=Path(),
                success=False,
                error="ERROR: [youtube] The page needs to be reloaded.",
            )
            fallback_ok = DownloadResult(
                title="Test Video",
                filepath=Path(tmp_dir) / "Test Video.mp4",
                subtitle_files=[Path(tmp_dir) / "Test Video.en.srt"],
                success=True,
            )

            with patch.object(
                downloader,
                "_execute_download",
                side_effect=[auth_fail, fallback_ok],
            ) as mock_exec:
                result = downloader.download(
                    "https://www.youtube.com/watch?v=test", config
                )

        self.assertTrue(result.success)
        self.assertEqual(mock_exec.call_count, 2)
        self.assertTrue(mock_exec.call_args_list[0].kwargs["use_cookies"])
        self.assertFalse(mock_exec.call_args_list[1].kwargs["use_cookies"])

    def test_execute_download_succeeds_if_secondary_subtitle_fails_after_en_saved(
        self,
    ) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            out_dir = Path(tmp_dir)
            video_path = out_dir / "Sample Video.mp4"
            en_sub_path = out_dir / "Sample Video.en.srt"
            video_path.write_bytes(b"video")
            en_sub_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")

            config = DownloadConfig(
                output_dir=out_dir,
                subtitle_config=SubtitleConfig(languages=["en", "ru"]),
            )
            info = {
                "id": "vid123",
                "title": "Sample Video",
                "subtitles": {"en": [{}], "ru": [{}]},
                "automatic_captions": {},
            }

            mock_ydl = MagicMock()
            mock_ydl.__enter__.return_value = mock_ydl
            mock_ydl.prepare_filename.return_value = str(out_dir / "Sample Video.mp4")
            mock_ydl.extract_info.side_effect = [
                info,
                yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests"),
            ]

            with patch("apps.films.services.yt_dlp.YoutubeDL", return_value=mock_ydl):
                result = downloader._execute_download(
                    "https://www.youtube.com/watch?v=vid123",
                    config,
                    use_cookies=False,
                )

        self.assertTrue(result.success)
        self.assertEqual(result.filepath, video_path)
        self.assertIn(en_sub_path, result.subtitle_files)

    def test_load_bilingual_subtitles_prevents_bleeding(self) -> None:
        en_content: str = (
            "1\n00:00:00,000 --> 00:00:05,000\nFirst sentence here.\n\n"
            "2\n00:00:05,000 --> 00:00:10,000\nSecond sentence begins.\n"
        )
        ru_content: str = (
            "1\n00:00:00,000 --> 00:00:05,050\nПервое предложение.\n\n"
            "2\n00:00:05,050 --> 00:00:10,000\nВторое предложение.\n"
        )
        with NamedTemporaryFile(
            mode="w", suffix=".en.srt", delete=False, encoding="utf-8"
        ) as en_f:
            en_f.write(en_content)
            en_path = Path(en_f.name)

        with NamedTemporaryFile(
            mode="w", suffix=".ru.srt", delete=False, encoding="utf-8"
        ) as ru_f:
            ru_f.write(ru_content)
            ru_path = Path(ru_f.name)

        try:
            grouper = SubtitleGrouper(target_words=2, max_words=4)
            result = load_bilingual_subtitles(en_path, ru_path, grouper=grouper)
            self.assertEqual(len(result), 2)
            self.assertEqual(result[0]["ru"], "Первое предложение.")
            self.assertEqual(result[1]["ru"], "Второе предложение.")
        finally:
            en_path.unlink(missing_ok=True)
            ru_path.unlink(missing_ok=True)


class YtDlpDownloaderTests(SimpleTestCase):
    def test_build_options_omits_player_client_and_ignoreerrors(self) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            config = DownloadConfig(output_dir=Path(tmp_dir))
            opts = downloader._build_options(config, use_cookies=False)

        self.assertNotIn("ignoreerrors", opts)
        extractor_args = opts.get("extractor_args", {})
        self.assertNotIn("youtube", extractor_args)

    def test_download_retries_without_cookies_on_auth_error(self) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            config = DownloadConfig(output_dir=Path(tmp_dir))
            auth_fail = DownloadResult(
                title="",
                filepath=Path(),
                success=False,
                error="ERROR: [youtube] The page needs to be reloaded.",
            )
            fallback_ok = DownloadResult(
                title="Test Video",
                filepath=Path(tmp_dir) / "Test Video.mp4",
                subtitle_files=[Path(tmp_dir) / "Test Video.en.srt"],
                success=True,
            )

            with patch.object(
                downloader,
                "_execute_download",
                side_effect=[auth_fail, fallback_ok],
            ) as mock_exec:
                result = downloader.download(
                    "https://www.youtube.com/watch?v=test", config
                )

        self.assertTrue(result.success)
        self.assertEqual(mock_exec.call_count, 2)
        self.assertTrue(mock_exec.call_args_list[0].kwargs["use_cookies"])
        self.assertFalse(mock_exec.call_args_list[1].kwargs["use_cookies"])

    def test_execute_download_succeeds_if_secondary_subtitle_fails_after_en_saved(
        self,
    ) -> None:
        downloader = YtDlpDownloader()
        with TemporaryDirectory() as tmp_dir:
            out_dir = Path(tmp_dir)
            video_path = out_dir / "Sample Video.mp4"
            en_sub_path = out_dir / "Sample Video.en.srt"
            video_path.write_bytes(b"video")
            en_sub_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")

            config = DownloadConfig(
                output_dir=out_dir,
                subtitle_config=SubtitleConfig(languages=["en", "ru"]),
            )
            info = {
                "id": "vid123",
                "title": "Sample Video",
                "subtitles": {"en": [{}], "ru": [{}]},
                "automatic_captions": {},
            }

            mock_ydl = MagicMock()
            mock_ydl.__enter__.return_value = mock_ydl
            mock_ydl.prepare_filename.return_value = str(out_dir / "Sample Video.mp4")
            mock_ydl.extract_info.side_effect = [
                info,
                yt_dlp.utils.DownloadError("HTTP Error 429: Too Many Requests"),
            ]

            with patch("apps.films.services.yt_dlp.YoutubeDL", return_value=mock_ydl):
                result = downloader._execute_download(
                    "https://www.youtube.com/watch?v=vid123",
                    config,
                    use_cookies=False,
                )

        self.assertTrue(result.success)
        self.assertEqual(result.filepath, video_path)
        self.assertIn(en_sub_path, result.subtitle_files)
