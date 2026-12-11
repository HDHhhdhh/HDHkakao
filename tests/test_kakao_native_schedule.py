"""Regression checks for the real native automation failures (no live UI)."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
import unittest
from types import SimpleNamespace
import hashlib
import json

from PIL import Image, ImageDraw

from kakao_native_schedule import BODY_PLACEHOLDER, NativeScheduleDriver, NativeWindow, NewWindowTimeout
from kakao_schedule_readback import ScheduleReadbackError, time_field_point
from kakao_sender import FocusSafetyError, MessageRow, ScheduleDraftConflictError
from kakao_windows_ocr import OcrResult, OcrLine, OcrRect, OcrWord


def ocr(text):
    rect=OcrRect(5,5,150,20)
    return OcrResult(600,90,"ko",(OcrLine(text,(OcrWord(text,rect),),rect),))


def draw_submit_button(path, left=304, color="#fee500"):
    image = Image.new("RGB", (740, 1200), "white")
    box = (left, 1084, left + 172, 1160)
    image.paste(color, box)
    ImageDraw.Draw(image).text((left + 70, 1115), "OK", fill="black")
    image.save(path)
    return box


class NativeScheduleTests(unittest.TestCase):
    def driver(self):
        d=NativeScheduleDriver.__new__(NativeScheduleDriver)
        d.gui=Mock();d.gui.IsIconic.return_value=False;d.process=Mock();d.user=Mock();d.input=Mock()
        d.guard=Mock();d.capture=Mock();d.log=Mock();d.check=Mock()
        d.owned_draft = None
        d.activate=Mock(side_effect=lambda window:window)
        return d

    def test_count_selects_pending_not_completed_and_rejects_wrong_header(self):
        d=self.driver()
        board=NativeWindow(1,'브리핑 보드','EVA',2,(0,0,740,1200))
        d.windows=Mock(return_value=[board]);d.activate=Mock(return_value=board)
        d.click=Mock();d.close_window=Mock();d.crop_ocr=Mock(return_value=ocr('대기 54개'))
        with patch('kakao_native_schedule.time.sleep'):
            self.assertEqual(d.read_pending_count(),54)
        self.assertEqual(d.click.call_args_list[0].args[1:3],(100,298))
        d.close_window.assert_called_once_with(board)
        for text in ('완료 14개','대기 101개','대기 S4개',''):
            d.close_window.reset_mock();d.crop_ocr.return_value=ocr(text)
            with patch('kakao_native_schedule.time.sleep'),self.assertRaises(ScheduleReadbackError):
                d.read_pending_count()
            d.close_window.assert_not_called()

    def test_opening_list_closes_only_unchanged_new_draft(self):
        d=self.driver()
        chat=NativeWindow(1,'fixture','EVA',2,(0,0,760,960))
        form=NativeWindow(2,'예약 메시지','EVA',2,(0,0,740,1200))
        board=NativeWindow(3,'브리핑 보드','EVA',2,(740,0,1480,1200))
        d.windows=Mock(return_value=[chat]);d.activate=Mock(side_effect=lambda w:w)
        d.open_form=Mock(return_value=form);d.body=Mock(return_value=BODY_PLACEHOLDER)
        d.click_form=Mock();d.wait_new=Mock(return_value=board);d.close_window=Mock()
        self.assertEqual(d.open_board(chat),board)
        d.close_window.assert_called_once_with(form)
        self.assertEqual([c.args[0] for c in d.activate.call_args_list],[chat,form,board])
        d.body.side_effect=[BODY_PLACEHOLDER,'new draft'];d.close_window.reset_mock()
        with self.assertRaises(FocusSafetyError):d.open_board(chat)
        d.close_window.assert_not_called()

    def test_draft_cleanup_refuses_unowned_form_or_unrelated_confirmation(self):
        d=self.driver()
        form=NativeWindow(2,'예약 메시지','EVA',2,(0,0,740,1200))
        dialog=NativeWindow(3,'','EVA',2,(100,400,620,630))
        d.close_window=Mock();d.windows=Mock(return_value=[form])
        with self.assertRaises(FocusSafetyError):d.close_draft(form)
        d.close_window.assert_not_called()
        self.set_owned_draft(d, form)
        d.gui.IsWindow.return_value=True;d.gui.IsWindowVisible.return_value=True
        d.wait_new=Mock(return_value=dialog);d.gui.GetWindow.return_value=999
        d.click=Mock()
        with self.assertRaises(FocusSafetyError):d.close_draft(form)
        d.click.assert_not_called()

    def test_draft_cleanup_never_confirms_delete_or_other_prompts(self):
        d=self.driver()
        form=NativeWindow(2,'예약 메시지','EVA',2,(0,0,740,1200))
        dialog=NativeWindow(3,'','EVA',2,(100,400,620,630))
        self.set_owned_draft(d, form)
        d.close_window=Mock();d.windows=Mock(return_value=[form])
        d.gui.IsWindow.return_value=True;d.gui.IsWindowVisible.return_value=True
        d.wait_new=Mock(return_value=dialog);d.gui.GetWindow.return_value=2;d.click=Mock()
        with patch('kakao_native_schedule.recognize_image',return_value=ocr('삭제하시겠습니까? 확인 취소')):
            with self.assertRaises(FocusSafetyError):d.close_draft(form)
        d.click.assert_not_called()

    @staticmethod
    def set_owned_draft(driver, form):
        row = MessageRow(1, "학생", "원문", scheduled_at=datetime(2099, 1, 1, 10))
        driver.owned_draft = (form, 11, row)
        driver.body_edit = Mock(return_value=11)
        driver.body = Mock(return_value=row.text)
        driver.read_form_recipient = Mock(return_value=(ocr(row.chat_name), Path("recipient.png")))

    def test_cleanup_confirms_only_unmodified_draft_written_by_this_attempt(self):
        driver = self.driver()
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        dialog = NativeWindow(3, "", "EVA", 2, (100, 400, 622, 629))
        self.set_owned_draft(driver, form)
        driver.windows = Mock(return_value=[form])
        driver.close_window = Mock()
        driver.wait_new = Mock(return_value=dialog)
        driver.respond_to_draft_cancel_prompt = Mock()
        driver.gui.IsWindow.side_effect = [True, False]

        driver.body.return_value = "사용자가 바꾼 초안"
        driver.discard_owned_draft()
        driver.close_window.assert_not_called()
        driver.respond_to_draft_cancel_prompt.assert_not_called()

        driver.body.return_value = "원문"
        driver.discard_owned_draft()
        driver.close_window.assert_called_once_with(form)
        driver.respond_to_draft_cancel_prompt.assert_called_once_with(form, dialog, "확인")
        self.assertIsNone(driver.owned_draft)

    def test_preflight_preserves_open_draft_even_if_csv_body_and_recipient_would_match(self):
        driver = self.driver()
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        driver.windows = Mock(return_value=[form])
        driver.close_window = Mock()
        driver.click = Mock()
        with self.assertRaises(ScheduleDraftConflictError):
            driver.check_no_open_draft()
        driver.close_window.assert_not_called()
        driver.click.assert_not_called()
        driver.activate.assert_not_called()
        driver.windows.return_value = []
        driver.check_no_open_draft()

    def test_form_with_unexpected_or_unreadable_body_does_not_paste_or_close(self):
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        for reads in (["`"], ["사용자 초안"], [FocusSafetyError("read failed")], ["", "사용자 입력"]):
            with self.subTest(reads=reads):
                driver = self.driver()
                driver.body = Mock(side_effect=reads)
                driver.body_edit = Mock(return_value=11)
                driver.gui.GetWindowRect.return_value = (30, 40, 50, 60)
                driver.click = Mock()
                driver.close_window = Mock()
                with patch("kakao_native_schedule.set_clipboard") as clipboard:
                    with self.assertRaises(ScheduleDraftConflictError):
                        driver.fill_body(form, "CSV 원문")
                    driver.discard_owned_draft()
                clipboard.assert_not_called()
                driver.input.hotkey.assert_not_called()
                driver.close_window.assert_not_called()
                self.assertEqual(driver.click.call_count, int(len(reads) == 2))

    def test_placeholder_and_empty_body_follow_normal_exact_readback(self):
        driver = self.driver()
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        driver.body_edit = Mock(return_value=11)
        driver.body = Mock(side_effect=[BODY_PLACEHOLDER, "", "첫 줄\r\n다음 줄"])
        driver.gui.GetWindowRect.return_value = (30, 40, 50, 60)
        driver.click = Mock()
        with patch("kakao_native_schedule.set_clipboard") as clipboard, patch("kakao_native_schedule.time.sleep"):
            self.assertEqual(driver.fill_body(form, "첫 줄\n다음 줄"), 11)
        clipboard.assert_called_once_with("첫 줄\n다음 줄")
        driver.input.hotkey.assert_called_once_with("ctrl", "v")

    def test_body_rereads_once_if_text_changes_during_read(self):
        driver = self.driver()
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        driver.body_edit = Mock(return_value=11)
        driver.gui.SendMessage.side_effect = [0, 1, 1, 1]

        def copy_text(_handle, _message, _size, buffer):
            if driver.user.SendMessageW.call_count == 1:
                return 0
            buffer.value = "글"
            return 1

        driver.user.SendMessageW.side_effect = copy_text
        self.assertEqual(driver.body(form), "글")
        self.assertEqual(driver.user.SendMessageW.call_count, 2)

    def test_reviewed_samples_require_exact_pixels_and_never_replace_csv_name(self):
        root=Path(__file__).resolve().parents[1]
        manifest=root/'native_schedule_recipient_samples.json'
        if not manifest.is_file():
            self.skipTest('Private reviewed production samples are not published.')
        samples=json.loads(manifest.read_text(encoding='utf-8'))['samples']
        for sample in samples:
            label=sample['observed_label']
            wrong='다른 대상 · '+label
            source=root/sample['image']
            with Image.open(source) as image:
                crop=image.convert('RGB')
            self.assertEqual(list(crop.size),sample['size'])
            self.assertEqual(hashlib.sha256(crop.tobytes()).hexdigest(),sample['pixel_sha256'])
            d=self.driver()
            d.crop_ocr=Mock(side_effect=AssertionError('Exact reviewed pixels should not require OCR'))
            box=(0,0,*crop.size)
            self.assertEqual(d.read_recipient(source,box,expected_names={label}).text,label)
            d.crop_ocr.assert_not_called()
            with self.assertRaises(ScheduleReadbackError):
                d.read_recipient(source,box,expected_names={wrong})
            with TemporaryDirectory() as temporary:
                changed=crop.copy()
                changed.putpixel((0,0),(254,255,255))
                path=Path(temporary)/'different.png'
                changed.save(path)
                self.assertIsNone(d.read_recipient_sample(path,box,allowed={''.join(label.split())}))

    def test_reviewed_catalog_contains_no_duplicate_or_unverifiable_samples(self):
        root=Path(__file__).resolve().parents[1]
        manifest=root/'native_schedule_recipient_samples.json'
        if not manifest.is_file():
            self.skipTest('Private reviewed production samples are not published.')
        samples=json.loads(manifest.read_text(encoding='utf-8'))['samples']
        self.assertEqual(len(samples),len({entry['pixel_sha256'] for entry in samples}))
        for sample in samples:
            with Image.open(root/sample['image']) as image:
                pixels=image.convert('RGB')
            self.assertEqual(hashlib.sha256(pixels.tobytes()).hexdigest(),sample['pixel_sha256'])
            self.assertEqual(list(pixels.size),sample['size'])

    def test_recipient_needs_two_independent_equal_readings(self):
        d=self.driver()
        d.crop_ocr=Mock(side_effect=[ocr("A 저현2 학생타"),ocr("A 저현2 학생카"),ocr("A 저현2 학생카")])
        result=d.read_recipient(Path('saved.png'),(1,2,3,4))
        self.assertEqual(result.text,"A 저현2 학생카")
        self.assertEqual(d.crop_ocr.call_count,3)

    def test_mapped_prepare_rejects_mismatched_or_unresolved_room_before_opening_form(self):
        chat = NativeWindow(1, "실제 대상", "EVA", 2, (20, 30, 780, 1310))
        item = MessageRow(2, chat.title, "본문", scheduled_at=datetime(2099, 1, 1, 10))
        for resolved in (SimpleNamespace(resolved=True, chat_id="999"),
                         SimpleNamespace(resolved=False, chat_id=None)):
            with self.subTest(resolved=resolved):
                d = self.driver()
                d._known_chat_ids = ("123", "999")
                d._pc_chat_map = None
                provider = Mock()
                provider.resolve_window_rect_candidate.return_value = resolved
                d.windows = Mock(return_value=[])
                d.open_chat = Mock(return_value=chat)
                d.open_form = Mock()
                with patch("kakao_native_schedule.discover_pc_chat_map",
                           return_value=SimpleNamespace(provider=provider)) as discover:
                    with self.assertRaises(FocusSafetyError):
                        d.prepare(item, expected_chat_id="123")
                discover.assert_called_once_with(("123", "999"))
                provider.resolve_window_rect_candidate.assert_called_once_with(20, 30, 760, 1280)
                d.open_form.assert_not_called()

    def test_mapped_readback_uses_date_and_time_without_recipient_ocr(self):
        d = self.driver()
        form = NativeWindow(2, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        d.capture_form = Mock(return_value=Path("ready.png"))
        d.read_recipient = Mock(side_effect=AssertionError("Recipient OCR is not used"))
        rect = OcrRect(20, 25, 150, 20)
        def field(text):
            return OcrResult(240, 100, "ko", (OcrLine(text, (OcrWord(text, rect),), rect),))
        d.read_date = Mock(return_value=field("2026.12.10 (목)"))
        d.crop_ocr = Mock(return_value=field("오후 10:15"))
        observed, _, _ = d.read_form(form, read_recipient=False)
        self.assertEqual(observed.chat_name, "")
        self.assertEqual(observed.scheduled_at, datetime(2026, 12, 10, 22, 15))

    def test_recipient_preserves_digit_and_rejects_no_consensus(self):
        d=self.driver()
        d.crop_ocr=Mock(side_effect=[ocr("A 안곡1 학생파"),ocr("A 안곡 학생파"),ocr("A 안곡1 학생파")])
        self.assertEqual(d.read_recipient(Path('saved.png'),(1,2,3,4)).text,"A 안곡1 학생파")
        d.crop_ocr=Mock(side_effect=[ocr("이름1"),ocr("이름2"),ocr("이름3")])
        with self.assertRaises(ScheduleReadbackError):d.read_recipient(Path('saved.png'),(1,2,3,4))

    def test_minimized_window_is_not_a_receipt_image(self):
        d=self.driver();d.gui.IsIconic.return_value=True
        window=NativeWindow(1,'chat','EVA',2,(-32000,-32000,-31686,-31950))
        with patch('PIL.ImageGrab.grab') as grab,self.assertRaises(FocusSafetyError):
            NativeScheduleDriver.capture(d,window,'receipt')
        grab.assert_not_called()

    def test_print_notification_covering_recipient_uses_only_form_pixels(self):
        form = NativeWindow(11, '예약 메시지', 'EVA', 2, (729,178,1469,1378))
        driver = self.driver()
        # Notification in the failed capture covered the left 430 pixels
        # through y=810, including the upper half of the recipient label.
        driver.gui.WindowFromPoint.side_effect = lambda pt: (
            22 if pt[0]-729 < 430 and 510 <= pt[1]-178 <= 810 else 11)
        driver.gui.GetAncestor.side_effect = lambda hit, _: hit
        with TemporaryDirectory() as directory:
            driver.output, driver.seq = Path(directory), 0
            img = Image.new("RGB", (740,1200), "white")
            ImageDraw.Draw(img).text((147,800), "Read me", fill="black")
            with patch("PIL.ImageGrab.grab", return_value=img) as grab:
                path = NativeScheduleDriver.capture(driver, form, "form-readback", form_fields=True)
                grab.assert_called_once_with(window=form.handle)
                with Image.open(path) as saved:
                    self.assertEqual(img.tobytes(), saved.tobytes())
            driver.gui.IsWindowEnabled.return_value = False
            with patch("PIL.ImageGrab.grab") as grab, self.assertRaises(FocusSafetyError):
                NativeScheduleDriver.capture(driver, form, "ready", form_fields=True)
            grab.assert_not_called()

    def test_recipient_ink_recovery_needs_two_exact_observations(self):
        d=self.driver()
        d.crop_ocr=Mock(return_value=ocr('A 대진2 학생각'))
        d.clean_recipient_ocr=Mock(side_effect=[ocr('A 대진2 학생각'),ocr('A 대진2 학생하'),ocr('A 대진2 학생하')])
        result=d.read_recipient(Path('saved.png'),(1,2,3,4),expected_names={'A 대진2 학생하'})
        self.assertEqual(result.text,'A 대진2 학생하')
        self.assertEqual([call.args[2] for call in d.clean_recipient_ocr.call_args_list],[100,140,180])

    def test_expected_name_cannot_replace_an_unread_character(self):
        d=self.driver()
        d.crop_ocr=Mock(return_value=ocr('A 대진2 학생각'))
        d.clean_recipient_ocr=Mock(side_effect=[ocr('A 대진2 학생각'),ocr('A 대진2 학생하'),ocr('A 대진2 학생각'),ocr('A 대진2 학생각')])
        d.spaced_recipient_ocr=Mock(side_effect=[ocr('A 대진2 학생각'),ocr('A 대진2 학생각')])
        with self.assertRaises(ScheduleReadbackError):
            d.read_recipient(Path('saved.png'),(1,2,3,4),expected_names={'A 대진2 학생하'})

    def test_ink_and_spacing_corroborate_the_same_full_single_target(self):
        target = 'A 예시2 학생하'
        misread = 'A 예시2 학생아'
        ink = ocr(target)
        driver = self.driver()
        driver.crop_ocr = Mock(return_value=ocr(misread))
        driver.clean_recipient_ocr = Mock(side_effect=[ocr(misread), ocr(misread), ink])
        driver.spaced_recipient_ocr = Mock(return_value=ocr(target.replace(' ', '')))
        result = driver.read_recipient(Path('saved.png'), (1,2,3,4), expected_names={target})
        self.assertIs(result, ink)
        driver.spaced_recipient_ocr.assert_called_once()

    def test_higher_ink_threshold_corroborates_a_single_exact_ink_read(self):
        driver = self.driver()
        target = 'A 예시1 학생한'
        similar = 'A 예시1 학생현'
        driver.crop_ocr = Mock(return_value=ocr(similar))
        driver.spaced_recipient_ocr = Mock(return_value=ocr(similar))
        driver.clean_recipient_ocr = Mock(side_effect=lambda path, box, threshold:
                                         ocr(target if threshold in (180, 210) else similar))
        result = driver.read_recipient(Path('saved.png'), (1,2,3,4), expected_names={target})
        self.assertEqual(result.text, target)
        self.assertEqual([call.args[2] for call in driver.clean_recipient_ocr.call_args_list],
                         [100, 140, 180, 210])

    def test_recipient_spacing_requires_two_exact_full_labels(self):
        d=self.driver()
        d.crop_ocr=Mock(return_value=ocr('A 고국2 학생갈'))
        d.clean_recipient_ocr=Mock(return_value=ocr('A 고국2 학생갈'))
        d.spaced_recipient_ocr=Mock(side_effect=[ocr('A 고국2 학생간'),ocr('A 고국2 학생간')])
        result=d.read_recipient(Path('saved.png'),(1,2,3,4),expected_names={'A 고국2 학생간'})
        self.assertEqual(result.text,'A 고국2 학생간')
        self.assertEqual(d.spaced_recipient_ocr.call_count,2)
        d.spaced_recipient_ocr=Mock(side_effect=[ocr('A 고국2 학생간'),ocr('A 고국 학생간')])
        with self.assertRaises(ScheduleReadbackError):
            d.read_recipient(Path('saved.png'),(1,2,3,4),expected_names={'A 고국2 학생간'})

    def test_raw_label_can_be_confirmed_by_spaced_rendering_for_one_target(self):
        target = 'A 예시1 학생가'
        similar = 'A 예시1 학생카'
        for raw_index in (0, 2):
            with self.subTest(raw_index=raw_index):
                driver = self.driver()
                raw = [ocr(similar) for _ in range(3)]
                raw[raw_index] = ocr(target)
                driver.crop_ocr = Mock(side_effect=raw)
                driver.clean_recipient_ocr = Mock(return_value=ocr(similar))
                driver.spaced_recipient_ocr = Mock(side_effect=[ocr(similar), ocr(target.replace(' ', ''))])
                result = driver.read_recipient(Path('saved.png'), (1,2,3,4), expected_names={target})
                self.assertIs(result, raw[raw_index])

    def test_one_raw_match_and_a_different_full_label_do_not_confirm_target(self):
        target = 'A 예시1 학생가'
        similar = 'A 예시2 학생가'
        driver = self.driver()
        driver.crop_ocr = Mock(side_effect=[ocr(target), ocr(similar), ocr(similar)])
        driver.clean_recipient_ocr = Mock(return_value=ocr(similar))
        driver.spaced_recipient_ocr = Mock(return_value=ocr(similar))
        with self.assertRaises(ScheduleReadbackError):
            driver.read_recipient(Path('saved.png'), (1,2,3,4), expected_names={target})

    def test_ampm_retry_reads_the_same_menu_before_selecting_the_observed_label(self):
        d=self.driver()
        form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
        popup=NativeWindow(2,'','EVA_Menu',2,(500,850,700,990))
        d.open_time_menu=Mock(return_value=popup)
        d.click_form=Mock();d.click=Mock();d.capture=Mock(return_value=Path('menu.png'))
        with patch('kakao_native_schedule.recognize_image',side_effect=[ocr('오전'),ocr('오후')]) as read:
            d.dropdown(form,'ampm','오후')
        self.assertEqual([call.kwargs['scale'] for call in read.call_args_list],[2,3])
        self.assertEqual([call.args[0] for call in read.call_args_list],[Path('menu.png'),Path('menu.png')])
        d.click.assert_called_once_with(popup,80.,15.,'ampm-select',allow_owned_popup=True)

    def test_time_menu_reobserves_hour_digits_after_timeout_without_submitting(self):
        driver = self.driver()
        form = NativeWindow(1, '예약 메시지', 'EVA', 2, (100, 200, 840, 1400))
        menu = NativeWindow(2, '', 'EVA_Menu', 2, (650, 1115, 730, 1400))
        driver.windows = Mock(return_value=[form])
        driver.click = Mock()
        driver.wait_new = Mock(side_effect=[NewWindowTimeout("timeout"), menu])
        driver.gui.GetWindow.return_value = form.handle
        with TemporaryDirectory() as temp:
            paths = []
            for attempt, hour_x in enumerate((86, 93)):
                image = Image.new("RGB", (740, 1200), "white")
                draw = ImageDraw.Draw(image)
                # Digits shift while the form dimensions stay fixed.
                for x, width in [(33, 19), (54, 19), (hour_x, 11), (128, 11), (141, 12)]:
                    draw.rectangle((480 + x, 890, 480 + x + width - 1, 910), fill="black")
                for y in (894, 904):
                    draw.rectangle((593, y, 595, y + 2), fill="black")
                crop = image.crop(driver.form_field_box(form, "time"))
                for scale in (.5, 1, 1.5):
                    scaled = crop.resize((round(crop.width * scale), round(crop.height * scale)))
                    for field, expected in (("hour", hour_x + 5), ("ampm", 42)):
                        x, _ = time_field_point(scaled, field)
                        self.assertAlmostEqual(x / scale, expected, delta=2)
                    minute_x, _ = time_field_point(scaled, "minute")
                    self.assertTrue(128 <= minute_x / scale <= 152)
                path = Path(temp) / f"{attempt}.png"
                image.save(path)
                paths.append(path)
            driver.capture = Mock(side_effect=paths)
            self.assertEqual(driver.open_time_menu(form, "hour"), menu)
            self.assertEqual([c.args[1:] for c in driver.click.call_args_list],
                             [(571., 900., "hour-field"), (578., 900., "hour-field")])
            driver.capture = Mock(return_value=paths[0])
            driver.click.reset_mock()
            driver.wait_new.side_effect = None
            driver.wait_new.return_value = menu
            driver.gui.GetWindow.return_value = 99
            with self.assertRaises(FocusSafetyError):
                driver.dropdown(form, "hour", 4)
            self.assertEqual([c.args[-1] for c in driver.click.call_args_list], ["hour-field"])
        with self.assertRaises(ScheduleReadbackError):
            time_field_point(Image.new("RGB", (234, 100), "white"), "minute")

    def test_missing_ampm_label_after_retry_never_selects_an_assumed_row(self):
        d=self.driver()
        form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
        d.open_time_menu=Mock(return_value=NativeWindow(2,'','EVA_Menu',2,(500,850,700,990)))
        d.click_form=Mock();d.click=Mock();d.capture=Mock(return_value=Path('menu.png'))
        with patch('kakao_native_schedule.recognize_image',side_effect=[ocr('오전'),ocr('오휴')]),self.assertRaises(ScheduleReadbackError):
            d.dropdown(form,'ampm','오후')
        d.click.assert_not_called()

    def test_hour_menu_starting_with_twelve_scrolls_down_to_observe_eleven(self):
        d=self.driver()
        form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
        popup=NativeWindow(2,'','EVA_Menu',2,(500,800,600,1400))
        d.open_time_menu=Mock(return_value=popup)
        d.click_form=Mock();d.click=Mock();d.capture=Mock(return_value=Path('menu.png'))
        d.gui.GetAncestor.return_value=popup.handle
        def numeric(values):
            lines=[]
            for i,value in enumerate(values):
                rect=OcrRect(20,20+i*50,30,20)
                word=OcrWord(str(value),rect)
                lines.append(OcrLine(str(value),(word,),rect))
            return OcrResult(100,600,'en-US',tuple(lines))
        with patch('kakao_native_schedule.recognize_image',side_effect=[numeric([12]),numeric([10,11])]),patch('kakao_dropdown_ocr.recognize_numeric_dropdown_image',return_value=numeric([12,1,2,3,4,5,6,7,8,9])),patch('kakao_dropdown_ocr.find_complete_numeric_option_center',side_effect=[ScheduleReadbackError('target not visible'),(35.,80.)]),patch('kakao_native_schedule.time.sleep'):
            d.dropdown(form,'hour',11)
        d.user.mouse_event.assert_called_once_with(0x0800,0,0,-360,0)
        d.click.assert_called_once_with(popup,35.,80.,'hour-select',allow_owned_popup=True)

    def test_raw_ocr_of_clipped_hour_is_scrolled_before_the_complete_target_is_selected(self):
        from PIL import ImageDraw
        d=self.driver();form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
        popup=NativeWindow(2,'','EVA_Menu',2,(500,800,568,1080))
        d.open_time_menu=Mock(return_value=popup)
        d.click_form=Mock();d.click=Mock();d.gui.GetAncestor.return_value=popup.handle
        def menu_result(values):
            lines=[]
            for value,y,h in values:
                rect=OcrRect(30,y,10,h)
                lines.append(OcrLine(str(value),(OcrWord(str(value),rect),),rect))
            return OcrResult(68,280,'en-US',tuple(lines))
        with TemporaryDirectory() as directory:
            clipped=Path(directory)/'clipped.png';complete=Path(directory)/'complete.png'
            for path in (clipped,complete):
                image=Image.new('RGB',(68,280),'white');draw=ImageDraw.Draw(image)
                for y in (29,89,149,209):draw.rectangle((30,y,39,y+16),fill='black')
                if path==clipped:draw.rectangle((30,269,39,272),fill='black')
                image.save(path)
            d.capture.side_effect=[clipped,complete,Path('selected.png')]
            raw=[menu_result([(11,269,4)]),menu_result([(11,209,17)])]
            full=menu_result([(7+i,29+60*i,17) for i in range(4)])
            with patch('kakao_native_schedule.recognize_image',side_effect=raw),patch('kakao_dropdown_ocr.recognize_numeric_dropdown_image',return_value=full) as read_full,patch('kakao_native_schedule.time.sleep'):
                d.dropdown(form,'hour',11)
            read_full.assert_called_once_with(clipped)
            d.user.mouse_event.assert_called_once_with(0x0800,0,0,-360,0)
            d.click.assert_called_once_with(popup,35.,217.5,'hour-select',allow_owned_popup=True)

    def test_date_retries_original_pixels_without_replacing_unread_characters(self):
        d=self.driver()
        d.crop_ocr=Mock(side_effect=[ocr('2026. 10. 2 (=)'),ocr('2026. 10.2 (금)')])
        self.assertEqual(d.read_date(Path('saved.png'),(1,2,3,4)).text,'2026. 10.2 (금)')
        d.crop_ocr=Mock(side_effect=[ocr('2026. 1O. 2 (금)'),ocr('2026. 10. 2 (=)')])
        with self.assertRaises(ScheduleReadbackError):d.read_date(Path('saved.png'),(1,2,3,4))

    def test_search_control_must_match_id_root_and_header_geometry(self):
        d=self.driver();main=NativeWindow(1,'카카오톡','EVA',2,(100,100,900,1700))
        d.children=Mock(return_value=[10,20,30])
        d.gui.GetDlgCtrlID.side_effect=lambda h:{10:100,20:100,30:200}[h]
        d.gui.GetAncestor.side_effect=lambda h,_:{10:1,20:999,30:1}[h]
        d.gui.GetWindowRect.return_value=(300,270,700,310)
        self.assertEqual(d.search_edit(main),10)
        d.gui.GetAncestor.return_value=1;d.gui.GetAncestor.side_effect=None
        with self.assertRaises(FocusSafetyError):d.search_edit(main)

    def test_keyboard_focus_must_be_the_exact_search_control(self):
        d=self.driver();main=NativeWindow(1,'카카오톡','EVA',2,(0,0,800,1600))
        d.process.GetWindowThreadProcessId.return_value=(99,2)
        d.search_edit=Mock(return_value=10)
        def info(_thread,pointer):
            pointer._obj.hwndFocus=20
            return True
        d.user.GetGUIThreadInfo.side_effect=info
        with self.assertRaises(FocusSafetyError):d.assert_search_focus(main,10)

    def test_missing_main_window_restores_once_and_checks_again_before_input(self):
        d = self.driver()
        main = NativeWindow(1, "카카오톡", "EVA", 2, (0, 0, 800, 1600))
        chat = NativeWindow(2, "학생", "EVA", 2, (0, 0, 800, 1600))
        d.windows = Mock(side_effect=[[], [main]])
        d.unique = Mock(return_value=chat)
        d.search_edit = Mock(return_value=10)
        d.assert_search_focus = Mock()
        d.gui.GetWindowRect.return_value = (0, 0, 200, 100)
        d.control_text = Mock(return_value=chat.title)
        d.click = Mock()
        with patch("kakao_native_schedule.focus_kakao_window_via_uia") as restore, patch("kakao_native_schedule.time.sleep"):
            self.assertEqual(d.open_chat(chat.title), chat)
            restore.assert_called_once()
            d.windows.side_effect = [[], []]
            d.input.reset_mock()
            with self.assertRaisesRegex(FocusSafetyError, "메인 창"):
                d.open_chat(chat.title)
            self.assertEqual(restore.call_count, 2)
            d.input.press.assert_not_called()

    def test_search_does_not_send_global_select_all_and_requires_focus_before_enter(self):
        d=self.driver();main=NativeWindow(1,'카카오톡','EVA',2,(0,0,800,1600));chat=NativeWindow(2,'학생','EVA',2,(100,100,900,1700))
        d.windows=Mock(return_value=[main]);d.unique=Mock(side_effect=lambda title:main if title=='카카오톡' else chat)
        d.activate=Mock(side_effect=lambda w:w);d.search_edit=Mock(return_value=10)
        d.assert_search_focus=Mock();d.gui.GetWindowRect.return_value=(200,150,600,200)
        d.click=Mock();d.control_text=Mock(return_value='학생')
        with patch('kakao_native_schedule.time.sleep'):
            self.assertEqual(d.open_chat('학생'),chat)
        d.input.hotkey.assert_not_called()
        d.input.press.assert_called_once_with('enter')
        self.assertEqual(d.assert_search_focus.call_count,2)
        d.input.reset_mock();d.user.SendMessageW.reset_mock()
        d.assert_search_focus=Mock(side_effect=FocusSafetyError('wrong focused Edit'))
        with patch('kakao_native_schedule.time.sleep'),self.assertRaises(FocusSafetyError):d.open_chat('학생')
        d.input.press.assert_not_called();d.user.SendMessageW.assert_not_called()

    def test_submission_is_persisted_before_click_and_missing_toast_blocks_retry(self):
        d=self.driver()
        with TemporaryDirectory() as temp:
            path=Path(temp)/'form.png';box=draw_submit_button(path)
            row=MessageRow(1,'학생','본문',scheduled_at=datetime(2099,1,1,10))
            form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200));chat=NativeWindow(2,'학생','EVA',2,(0,0,760,1280))
            d.body=Mock(return_value='본문');d.last_verification={'form_screenshot':str(path),'submit_button_box':box}
            d.capture.return_value=path;d.find_toast_image=Mock(side_effect=FocusSafetyError('no toast'))
            d.wait_submission_toast=Mock(side_effect=FocusSafetyError('no toast after timeout'))
            d.gui.IsWindow.return_value=False;journal=Mock();sequence=[]
            journal.mark_submitting.side_effect=lambda *a,**k:sequence.append('persist')
            def click(*args, before_input=None):
                before_input()
                sequence.append('click')
            d.click=Mock(side_effect=click)
            with self.assertRaises(FocusSafetyError):d.submit(row,chat,form,path,journal)
            self.assertEqual(d.click.call_args.args, (form, 390, 1122, "submit"))
            self.assertEqual(sequence,['persist','click'])
            journal.mark_unknown.assert_called_once();journal.mark_acknowledged.assert_not_called()

    def test_obscured_submit_point_does_not_commit_or_click(self):
        d=self.driver()
        with TemporaryDirectory() as temp:
            path=Path(temp)/'form.png';box=draw_submit_button(path)
            row=MessageRow(1,'fixture','body',scheduled_at=datetime(2099,1,1,10))
            form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
            chat=NativeWindow(2,'fixture','EVA',2,(0,0,760,1280))
            d.body=Mock(return_value='body');d.last_verification={'form_screenshot':str(path),'submit_button_box':box}
            d.capture.return_value=path;d.find_toast_image=Mock(side_effect=FocusSafetyError('no toast'))
            d.gui.GetAncestor.return_value=999
            journal=Mock()
            with self.assertRaises(FocusSafetyError):d.submit(row,chat,form,path,journal)
            d.gui.BringWindowToTop.assert_called_once_with(form.handle)
            d.input.click.assert_not_called()
            journal.mark_submitting.assert_not_called()
            journal.mark_unknown.assert_not_called()

    def test_mapped_submit_stops_before_commit_if_current_room_id_changes(self):
        d = self.driver()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "form.png"
            box = draw_submit_button(path)
            row = MessageRow(1, "fixture", "body", scheduled_at=datetime(2099, 1, 1, 10))
            form = NativeWindow(1, "예약 메시지", "EVA", 2, (0,0,740,1200))
            chat = NativeWindow(2, "fixture", "EVA", 2, (0,0,760,1280))
            d.body = Mock(return_value=row.text)
            d.last_verification = dict(form_screenshot=str(path), submit_button_box=box,
                                       verified_chat_id="123", verified_chat_handle=chat.handle,
                                       form_handle=form.handle, form_rect=form.rect)
            d.capture.return_value = path
            d.find_toast_image = Mock(return_value=None)
            d.verify_chat_id = Mock(side_effect=FocusSafetyError("room ID changed"))
            journal = Mock()
            with self.assertRaisesRegex(FocusSafetyError, "room ID changed"):
                d.submit(row, chat, form, path, journal)
            d.verify_chat_id.assert_called_once_with(chat, "123")
            d.input.click.assert_not_called()
            journal.mark_submitting.assert_not_called()

    def test_dispatch_commit_runs_after_hit_test_and_before_native_input(self):
        d=self.driver()
        with TemporaryDirectory() as temp:
            path=Path(temp)/'form.png';box=draw_submit_button(path)
            row=MessageRow(1,'fixture','body',scheduled_at=datetime(2099,1,1,10))
            form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
            chat=NativeWindow(2,'fixture','EVA',2,(0,0,760,1280))
            d.body=Mock(return_value='body');d.last_verification={'form_screenshot':str(path),'submit_button_box':box}
            d.capture.return_value=path;d.find_toast_image=Mock(side_effect=FocusSafetyError('no toast'))
            d.wait_submission_toast=Mock(side_effect=FocusSafetyError('no toast after timeout'))
            d.gui.IsWindow.return_value=False;journal=Mock();sequence=[]
            d.gui.GetAncestor.side_effect=lambda *args:sequence.append('hit_test') or form.handle
            journal.mark_submitting.side_effect=lambda *args,**kwargs:sequence.append('persist')
            d.input.click.side_effect=lambda *args,**kwargs:sequence.append('input')
            with patch('kakao_native_schedule.time.sleep'),self.assertRaises(FocusSafetyError):
                d.submit(row,chat,form,path,journal)
            self.assertEqual(sequence,['hit_test','persist','input'])
            journal.mark_unknown.assert_called_once()
            self.assertTrue(journal.mark_submitting.call_args.kwargs['evidence']['click_guard_passed'])

    def test_failed_commit_cannot_reach_native_input(self):
        d=self.driver()
        form=NativeWindow(1,'예약 메시지','EVA',2,(0,0,740,1200))
        d.gui.GetAncestor.return_value=form.handle
        commit=Mock(side_effect=OSError('disk full'))
        with self.assertRaises(OSError):d.click_form(form,180,562,'submit',before_input=commit)
        d.input.click.assert_not_called()

    def test_detect_submit_in_both_layouts_but_reject_disabled_or_list_button(self):
        d = self.driver()
        form = NativeWindow(1, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        with TemporaryDirectory() as temp:
            path = Path(temp) / "form.png"
            d.crop_ocr = Mock(return_value=ocr("예약"))
            for left in (268, 304):
                box = draw_submit_button(path, left)
                self.assertEqual(d.read_submit_button(path, form), box)
                d.crop_ocr.assert_called_with(path, box, "submit-button")
            d.crop_ocr.return_value = ocr("예약 목록 보기")
            with self.assertRaises(ScheduleReadbackError):
                d.read_submit_button(path, form)
            draw_submit_button(path, color="lightgrey")
            with self.assertRaises(ScheduleReadbackError):
                d.read_submit_button(path, form)

    def test_button_moved_after_verification_prevents_any_submission(self):
        d = self.driver()
        form = NativeWindow(1, "예약 메시지", "EVA", 2, (0, 0, 740, 1200))
        row = MessageRow(1, "fixture", "body", scheduled_at=datetime(2099, 1, 1, 10))
        chat = NativeWindow(2, row.chat_name, "EVA", 2, (0, 0, 760, 1280))
        with TemporaryDirectory() as temp:
            ready, moved = (Path(temp) / name for name in ("ready.png", "moved.png"))
            box = draw_submit_button(ready)
            draw_submit_button(moved, left=268)
            d.last_verification = {"form_screenshot": str(ready), "submit_button_box": box}
            d.capture.side_effect = [ready, moved]
            d.body = Mock(return_value=row.text)
            d.find_toast_image = Mock(side_effect=FocusSafetyError("no toast"))
            journal = Mock()
            with self.assertRaisesRegex(FocusSafetyError, "예약 버튼이 변경"):
                d.submit(row, chat, form, ready, journal)
            journal.mark_submitting.assert_not_called()
            d.input.click.assert_not_called()


if __name__=='__main__':unittest.main()
