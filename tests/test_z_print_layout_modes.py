# -*- coding: utf-8 -*-
from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class PrintLayoutSourceContractTest(unittest.TestCase):
    def test_visible_print_ui_offers_album_four_and_previous_choices(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "templates" / "index.html").read_text(encoding="utf-8")
        print_html = (root / "templates" / "print.html").read_text(encoding="utf-8")
        js_files = sorted((root / "assets").glob("app-A*.js"))
        css_files = sorted((root / "assets").glob("app-A*.css"))
        self.assertEqual(len(js_files), 1)
        self.assertEqual(len(css_files), 1)
        js = js_files[0].read_text(encoding="utf-8")
        css = css_files[0].read_text(encoding="utf-8")

        for marker in (
            'data-print-layout="landscape"',
            'data-print-layout="portrait"',
            'data-print-caption-mode="inline"',
            'data-print-caption-mode="separate"',
            'data-print-style="sidelabel"',
            'data-print-style="one"',
            'data-print-style="two"',
            'data-print-style="four"',
            'data-print-style="custom"',
            "侧签 · 两行",
        ):
            self.assertIn(marker, html)
        self.assertIn('data-print-style="sidelabel"', html)
        self.assertIn('data-print-style="album4" aria-pressed="true"', html)
        self.assertIn('selectPrintStyle("album4")', js)
        self.assertIn('class="album-fields"', print_html)
        self.assertIn("照片号", print_html)
        self.assertIn("<b>题名</b>", print_html)
        self.assertIn("slip.unit_name_label or print_leaf_name_label(project)", print_html)
        self.assertIn("拍摄时间", print_html)
        self.assertIn("摄影者", print_html)
        self.assertIn("地点", print_html)
        self.assertIn('class="side-row side-slip-{{ slip_side }}"', print_html)
        self.assertNotIn('class="side-midline"', print_html)
        self.assertNotIn("side-midline", print_html)
        self.assertIn("height: 248mm;", print_html)
        self.assertIn('data-print-slip-side="left"', html)
        self.assertIn('data-print-slip-side="right"', html)
        self.assertIn('id="printSetupSlipSide"', html)
        self.assertIn('params.set("slip_side"', js)
        self.assertIn("setPrintSlipSide", js)
        self.assertIn("print_slip_side", js)
        self.assertIn("word-break: break-all;", print_html)
        slip_row_css = print_html.split(".slip-row {", 1)[1].split("}", 1)[0]
        self.assertIn("font-size: 7.5pt;", slip_row_css)
        self.assertNotIn("font-size: 9pt;", slip_row_css)
        self.assertIn("grid-template-columns: 11mm", slip_row_css)
        self.assertIn("border-bottom: 1px solid #111;", slip_row_css)
        self.assertIn(".slip-row:last-child { border-bottom: 0; }", print_html)
        slip_k_css = print_html.split(".slip-k {", 1)[1].split("}", 1)[0]
        self.assertIn("border-right: 1px solid #111;", slip_k_css)
        self.assertIn("grid-template-columns: {{ side_photo_w }}mm minmax(0, {{ side_slip_w }}mm);", print_html)
        self.assertIn("side-slip-left .side-slip { order: -1; }", print_html)
        self.assertIn("gap: {{ side_separator }}mm;", print_html)
        side_row_start = print_html.index(".side-row {")
        side_row_css = print_html[side_row_start:print_html.index(".side-photo {", side_row_start)]
        self.assertIn("height: {{ side_row_h }}mm;", side_row_css)
        self.assertNotIn("height: 100%;", side_row_css.replace("max-height: 100%;", ""))
        self.assertNotIn("min-height: {{ side_row_h }}", side_row_css)
        side_img_css = print_html.split(".side-photo .photo-frame img", 1)[1].split("}", 1)[0]
        self.assertIn("object-fit: cover;", side_img_css)
        self.assertIn(".side-photo .photo-frame img.pr-90", print_html)
        self.assertIn(".side-photo .photo-frame img.pr-270", print_html)
        label_order = ["题名", "照片号", "{{ slip.unit_name_label or print_leaf_name_label(project) }}", "拍摄时间", "摄影者", "地点"]
        positions = [print_html.index(f"<b>{name}</b>") for name in label_order]
        self.assertEqual(positions, sorted(positions))
        slip_v = print_html.split(".slip-v {", 1)[1].split("}", 1)[0]
        self.assertNotIn("line-clamp", slip_v)
        self.assertNotIn("ellipsis", slip_v)
        self.assertNotIn("border-bottom", slip_v)
        self.assertNotIn("text-decoration", slip_v)
        self.assertIn("white-space: normal", slip_v)
        self.assertNotIn("<b>说明</b>", print_html)
        self.assertNotIn("<b>修筑</b>", print_html)
        self.assertNotIn("<b>单元工程及编号</b>", print_html)
        self.assertNotIn("slip-build", print_html)
        self.assertNotIn("竖版 · 上下双图", html)
        self.assertNotIn("横版 · 左右双图", html)
        self.assertIn("print-segment-group", css)
        self.assertIn('params.set("caption_mode"', js)
        self.assertIn('auto_fill: "1"', js)
        self.assertIn('caption_mode == "separate"', print_html)
        self.assertIn('class="page caption-sheet"', print_html)
        self.assertIn('caption_mode != "separate" and item.detail_rows', print_html)
        for margin_id in (
            "printSetupMarginTop",
            "printSetupMarginBottom",
            "printSetupMarginLeft",
            "printSetupMarginRight",
        ):
            field = html.split(f'id="{margin_id}"', 1)[1].split(">", 1)[0]
            self.assertIn('max="30"', field)
            self.assertIn('value="20"', field)
        self.assertIn(">顶部(mm)<", html)
        self.assertIn(">底部(mm)<", html)
        self.assertIn(">左(mm)<", html)
        self.assertIn(">右(mm)<", html)
        self.assertIn('margin_top_mm: "20"', js)
        self.assertIn('margin_top_mm: "8"', js)
        self.assertIn('applySavedPrintMargins()', js)
        self.assertIn('state.printStyle === "custom" && nextStyle === "custom"', js)
        self.assertIn('params.set("vertical_gap_mm", "2")', js)
        self.assertNotIn('margin_top_mm: "6"', js)
        self.assertNotIn('margin_top_mm: "5"', js)


class PrintLayoutGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import lazily and in an isolated data directory; this module is named
        # test_z_* so existing product tests establish their own environment first.
        cls.temp = tempfile.TemporaryDirectory(prefix="album-print-grid-")
        os.environ.setdefault("ALBUM_DATA_DIR", cls.temp.name)
        cls.appmod = importlib.import_module("app")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    @staticmethod
    def photos(count):
        return [
            {
                "id": f"SYDY{index:03d}",
                "orientation": "landscape",
                "rotation": 0,
                "detail_rows": [
                    {"label": "题名", "value": "测试照片"},
                    {"label": "编号", "value": f"SYDY{index:03d}"},
                    {"label": "施工部位", "value": "测试单元"},
                    {"label": "拍摄时间", "value": "2026-09-09"},
                ],
            }
            for index in range(1, count + 1)
        ]

    def settings(self, caption_mode="inline"):
        return {
            "print_margin_top_mm": 6,
            "print_margin_right_mm": 6,
            "print_margin_bottom_mm": 6,
            "print_margin_left_mm": 6,
            "print_horizontal_gap_mm": 3,
            "print_vertical_gap_mm": 3,
            "print_caption_position": "bottom",
            "print_caption_mode": caption_mode,
            "print_caption_size_mm": 7.5,
            "print_show_page_title": True,
            "print_single_alignment": "center",
            "print_auto_fill": True,
        }

    def assert_inside_page(self, layout, page_size, items, settings):
        paper_w, paper_h = (210.0, 297.0) if layout == "portrait" else (297.0, 210.0)
        page_w = paper_w - settings["print_margin_left_mm"] - settings["print_margin_right_mm"]
        page_h = paper_h - settings["print_margin_top_mm"] - settings["print_margin_bottom_mm"] - 7.0
        for item in items:
            self.assertGreater(item["_photo_w"], 0)
            self.assertGreater(item["_h"], 0)
            self.assertGreaterEqual(item["_left"], -0.2)
            self.assertGreaterEqual(item["_top"], -0.2)
            self.assertLessEqual(item["_left"] + item["_w"], page_w + 0.6)
            self.assertLessEqual(item["_top"] + item["_block_h"], page_h + 0.6)

    def test_layout_preset_does_not_override_independent_paper_direction(self):
        with self.appmod.app.test_request_context("/?style=two&layout=portrait"):
            self.assertEqual(self.appmod.print_layout_from_request(), "portrait")
            self.assertEqual(self.appmod.print_page_size_from_request(), 2)
        with self.appmod.app.test_request_context("/?style=four&layout=landscape"):
            self.assertEqual(self.appmod.print_layout_from_request(), "landscape")
            self.assertEqual(self.appmod.print_page_size_from_request(), 4)

    def test_one_two_four_fit_both_landscape_and_portrait_with_inline_labels(self):
        for layout in ("landscape", "portrait"):
            for page_size in (1, 2, 4):
                settings = self.settings("inline")
                pages = self.appmod.layout_fixed_photo_pages(
                    self.photos(page_size), layout, page_size, 185, 123, settings
                )
                self.assertEqual(len(pages), 1)
                self.assertEqual(len(pages[0]), page_size)
                self.assert_inside_page(layout, page_size, pages[0], settings)
                self.assertTrue(all(item["_caption_h"] > 0 for item in pages[0]))

    def test_separate_caption_mode_gives_the_photo_the_whole_cell(self):
        for layout in ("landscape", "portrait"):
            settings = self.settings("separate")
            pages = self.appmod.layout_fixed_photo_pages(self.photos(2), layout, 2, 185, 123, settings)
            self.assertEqual(len(pages), 1)
            self.assertTrue(all(item["_caption_h"] == 0 for item in pages[0]))
            self.assert_inside_page(layout, 2, pages[0], settings)

    def test_custom_count_is_centered_by_cell_allocator_and_never_overflows(self):
        settings = self.settings("inline")
        pages = self.appmod.layout_fixed_photo_pages(self.photos(5), "portrait", 5, 260, 172, settings)
        self.assertEqual(len(pages), 1)
        self.assertEqual(len(pages[0]), 5)
        self.assert_inside_page("portrait", 5, pages[0], settings)
        # Different slots must occupy different fixed cells rather than piling up at top-left.
        positions = {(item["_left"], item["_top"]) for item in pages[0]}
        self.assertEqual(len(positions), 5)

    def test_album_four_is_fixed_and_reads_only_the_active_project(self):
        app = self.appmod
        project = {"id": "selected", "project_name": "当前工程", "location": ""}
        with app.app.test_request_context("/?style=album4&layout=portrait&page_size=1&caption_mode=separate"), \
                mock.patch.object(app, "current_engineering_project", return_value=project), \
                mock.patch.object(app, "read_project_info", return_value={"location": "旧工程地点"}):
            settings = app.print_settings_from_request()
            self.assertEqual(app.print_layout_from_request(), "landscape")
            self.assertEqual(app.print_page_size_from_request(), 4)
            self.assertEqual(settings["print_caption_mode"], "inline")
            self.assertTrue(settings["album_crop"])
            self.assertEqual(settings["album_project"], "当前工程")
            self.assertEqual(settings["album_place"], "")
        with app.app.test_request_context("/?style=album4&image_fit=contain"):
            self.assertFalse(app.print_settings_from_request()["album_crop"])

    def test_album_four_binds_each_photo_and_preserves_source_records(self):
        app = self.appmod
        unit = {"project_name": "进口段", "source_fields": {"单位工程名称": "净水站"}}
        settings = {"print_style": "album4", "album_project": "供水工程", "album_place": "工程地点"}
        first = {"title": "现场记录", "id": "DEMO-2026-01-SY003", "site_part": "侧墙模板",
                 "photo_date": "2026年3月6日 12:34", "photographer": "项目部",
                 "archive": {"location_text": "具体地点"}, "orientation": "portrait"}
        photos = [first, {"original_name": "原文件.jpg", "process_name": "钢筋", "rotation": 90},
                  {"rotation": 270}, {}, {"title": "尾页"}]
        pages = app.layout_print_pages(photos, print_settings=settings, unit_project=unit)
        self.assertEqual([len(page) for page in pages], [4, 1])
        self.assertEqual(pages[0][0]["_album_heading"], "供水工程  ｜  净水站")
        self.assertEqual(pages[0][0]["_album_fields"],
                         ("现场记录", first["id"], "侧墙模板", "2026-03-06", "项目部", "具体地点"))
        self.assertEqual(pages[0][1]["_album_fields"], ("原文件.jpg", "", "进口段 钢筋", "", "", "工程地点"))
        self.assertEqual([p["_rotate"] for p in pages[0]], [90, 270, 90, 0])
        self.assertEqual(pages[1][0]["_album_fields"][0], "尾页")
        self.assertTrue(all("_album_fields" not in p and "_rotate" not in p for p in photos))
        self.assertEqual(app.layout_print_pages([], print_settings=settings, unit_project=unit), [])

    def test_album_four_batch_has_one_continuous_number_and_total_per_page(self):
        app = self.appmod
        settings = {"print_style": "album4", "album_project": "示例工程"}
        groups = []
        for name, count in [("一号单元", 5), ("二号单元", 2)]:
            unit = {"project_name": name}
            photos = [{"id": str(i), "title": "<校核>", "url": "/sample.jpg"} for i in range(count)]
            groups.append({"project_name": name,
                           "pages": app.layout_print_pages(photos, print_settings=settings, unit_project=unit)})
        app.assign_unique_print_page_numbers(groups)
        with app.app.test_request_context("/?style=album4"):
            doc = app.render_template("print.html", project={}, project_groups=groups, print_layout="landscape",
                                      print_page_size=4, print_settings=settings, category_label="施工影像")
        self.assertEqual(doc.count('class="album-fields"'), 7)
        self.assertEqual(doc.count('class="album-count"'), 3)
        for i in range(1, 4):
            self.assertIn(f"工程页 {i:03d} / 共 03 页", doc)
            self.assertIn(f'<footer class="album-foot">{i}</footer>', doc)
        self.assertIn("&lt;校核&gt;", doc)
        self.assertNotIn("<校核>", doc)
        self.assertNotIn('class="page caption-sheet"', doc)
        self.assertIn("@page { size: A4 landscape; margin: 0mm 0mm 0mm 0mm; }", doc)

    def test_side_label_photo_no_is_the_full_archive_id(self):
        photo_no = self.appmod.side_label_photo_no
        full_id = "YNLQ-2024-SG-1-01-006-SY001"
        self.assertEqual(photo_no({"id": full_id}), full_id)
        self.assertEqual(photo_no({"id": "UNIT-SY080"}), "UNIT-SY080")
        self.assertEqual(photo_no({"id": "YNLQ-2024-SG-1-01-001-SY008"}), "YNLQ-2024-SG-1-01-001-SY008")
        self.assertNotEqual(photo_no({"id": full_id}), "01")
        self.assertNotEqual(photo_no({"id": full_id}), "1")
        self.assertNotIn("01", photo_no({"id": "UNIT-SY080"}))

    def test_side_label_place_is_project_info_location(self):
        unit = {"location": "单元地点", "region": "山东省", "source_fields": {"地点": "别的地点", "工程地点": "划分表地点"}}
        with mock.patch.object(self.appmod, "current_engineering_project", return_value={"location": "北陈村", "region": "山东省"}):
            self.assertEqual(self.appmod.side_label_place(unit), "北陈村")
        with mock.patch.object(self.appmod, "current_engineering_project", return_value={"location": "", "region": "山东省"}):
            with mock.patch.object(self.appmod, "read_project_info", return_value={"location": "工地门口"}):
                self.assertEqual(self.appmod.side_label_place(unit), "工地门口")
        with mock.patch.object(self.appmod, "current_engineering_project", return_value={"location": "", "region": "山东省"}):
            with mock.patch.object(self.appmod, "read_project_info", return_value={"location": ""}):
                self.assertEqual(self.appmod.side_label_place(unit), "")

    def test_side_label_is_portrait_two_up_with_paper_slip_fields(self):
        with self.appmod.app.test_request_context("/?style=sidelabel&layout=landscape&page_size=4"):
            self.assertEqual(self.appmod.print_layout_from_request(), "portrait")
            self.assertEqual(self.appmod.print_page_size_from_request(), 2)
            settings = self.appmod.print_settings_from_request()
        self.assertEqual(settings["print_style"], "sidelabel")
        self.assertFalse(settings["print_show_page_title"])
        self.assertEqual(settings["print_image_fit"], "cover")
        with self.appmod.app.test_request_context("/?style=sidelabel&image_fit=contain"):
            forced = self.appmod.print_settings_from_request()
        self.assertEqual(forced["print_image_fit"], "cover")

        photos = self.photos(3)
        photos[0].update({
            "id": "YNLQ-2024-SG-1-01-006-SY001",
            "title": "阀门井",
            "photo_date": "2023-11-03",
            "photographer": "姜伟",
            "description": "",
            "process_name": "",
            "orientation": "landscape",
            "url": "/photos/sample.jpg",
        })
        photos[1].update({
            "id": "YNLQ-2024-SG-1-01-001-SY008",
            "title": "浇筑",
            "process_name": "钢筋笼安装",
            "photo_date": "2025-03-30",
            "url": "/photos/sample-2.jpg",
        })
        photos[2].update({
            "id": "UNIT-SY001",
            "title": "",
            "description": "描述不进题名",
            "original_name": "验收现场.jpg",
            "photo_date": "2026-04-13",
            "url": "/photos/sample-3.jpg",
        })
        unit = {
            "project_name": "别的工程名",
            "project_code": "internal-folder",
            "display_project_code": "GC-001-01-080",
            "location": "不该用的单元地点",
            "source_fields": {
                "单元工程名称": "★右岸Q11翼墙C30混凝土",
                "单元工程编码": "YNLQ-2024-SG-1-01-001",
            },
        }
        with mock.patch.object(self.appmod, "current_engineering_project", return_value={"location": "北陈村", "region": "山东省"}):
            pages = self.appmod.layout_side_label_pages(photos, unit)
        self.assertEqual(len(pages), 2)
        self.assertEqual([len(page) for page in pages], [2, 1])
        first, second = pages[0]
        solo = pages[1][0]
        metrics = self.appmod.side_label_metrics()
        five_w, five_h = self.appmod.PHOTO_5IN_LANDSCAPE
        self.assertAlmostEqual(metrics["photo_w"], five_w)
        self.assertAlmostEqual(metrics["row_h"], five_h)
        self.assertAlmostEqual(metrics["row_h"] / metrics["photo_w"], five_h / five_w, places=4)
        self.assertLessEqual(metrics["row_h"], metrics["band_h"])
        self.assertLessEqual(metrics["photo_w"] + metrics["pair_gap_mm"] + metrics["slip_w"], metrics["page_w"] + 0.05)
        self.assertLessEqual(metrics["slip_w"], 40.0)
        self.assertGreaterEqual(metrics["slip_w"], 36.0)
        self.assertGreaterEqual(first["_photo_w"] / first["_caption_w"], 2.6)
        self.assertAlmostEqual(first["_photo_w"], metrics["photo_w"])
        self.assertAlmostEqual(first["_caption_w"], metrics["slip_w"])
        self.assertEqual(first["_h"], first["_caption_h"])
        self.assertLess(first["_h"], first["_photo_w"])
        self.assertAlmostEqual(metrics["separator_mm"], 2.0)
        self.assertAlmostEqual(first["_top"], self.appmod._side_label_row_top(metrics, 0))
        self.assertAlmostEqual(second["_top"], self.appmod._side_label_row_top(metrics, 1))
        self.assertAlmostEqual(second["_top"] - (first["_top"] + first["_block_h"]), 2.0)
        self.assertEqual(first["_caption_position"], "right")
        self.assertLess(first["_top"] + first["_block_h"], metrics["page_h"] / 2)
        self.assertLess(second["_top"], metrics["page_h"] / 2)
        self.assertLess(first["_top"] + first["_block_h"], second["_top"])
        centered_top = (metrics["page_h"] - solo["_block_h"]) / 2
        self.assertLess(solo["_top"] + 20, centered_top)
        self.assertLessEqual(first["_w"], metrics["page_w"] + 0.05)
        two_rows = metrics["row_h"] * 2 + metrics["separator_mm"]
        self.assertLess(two_rows, metrics["page_h"])
        self.assertEqual(first["_side_label"]["title"], "阀门井")
        self.assertEqual(first["_side_label"]["photo_no"], "YNLQ-2024-SG-1-01-006-SY001")
        self.assertEqual(first["_side_label"]["unit_name"], "★右岸Q11翼墙C30混凝土")
        self.assertNotEqual(first["_side_label"]["title"], first["_side_label"]["unit_name"])
        self.assertNotIn("unit_code", first["_side_label"])
        self.assertNotIn("construction", first["_side_label"])
        self.assertEqual(first["_side_label"]["shot_at"], "2023.11.3")
        self.assertEqual(first["_side_label"]["photographer"], "姜伟")
        self.assertEqual(first["_side_label"]["place"], "北陈村")
        self.assertEqual(second["_side_label"]["title"], "浇筑")
        self.assertEqual(second["_side_label"]["photo_no"], "YNLQ-2024-SG-1-01-001-SY008")
        self.assertEqual(second["_side_label"]["unit_name"], "★右岸Q11翼墙C30混凝土")
        self.assertNotEqual(second["_side_label"]["photo_no"], "08")
        self.assertNotEqual(second["_side_label"]["photo_no"], "1")
        self.assertEqual(second["_side_label"]["shot_at"], "2025.3.30")
        self.assertEqual(solo["_side_label"]["photo_no"], "UNIT-SY001")
        self.assertEqual(solo["_side_label"]["title"], "验收现场.jpg")
        self.assertNotIn("描述不进题名", solo["_side_label"].values())
        self.assertEqual(solo["_side_label"]["unit_name"], "★右岸Q11翼墙C30混凝土")
        self.assertNotIn("unit_code", solo["_side_label"])

        with self.appmod.app.test_request_context("/?style=sidelabel"):
            rendered = self.appmod.render_template(
                "print.html",
                project={"project_code": "P", "project_name": "工程", "code": "P", "name": "工程"},
                photos=photos,
                project_groups=[{"level": "", "pages": [
                    {"unit_name": "单元", "items": pages[0], "print_page_number": 1},
                    {"unit_name": "单元", "items": pages[1], "print_page_number": 2},
                ]}],
                category="construction",
                category_label="施工单元影像",
                print_layout="portrait",
                print_page_size=2,
                print_settings=settings,
                watermark_text="",
            )
        self.assertIn("size: A4 portrait", rendered)
        self.assertEqual(rendered.count('class="side-row side-slip-right"'), 3)
        self.assertNotIn("side-midline", rendered)
        self.assertEqual(rendered.count('class="slip-row"'), 18)
        self.assertIn("side-slip-right", rendered)
        self.assertIn("gap: 2", rendered)
        for field in ("题名", "照片号", "单元工程名称", "拍摄时间", "摄影者", "地点"):
            self.assertIn(field, rendered)
        self.assertNotIn("单元工程及编号", rendered)
        self.assertIn("YNLQ-2024-SG-1-01-006-SY001", rendered)
        self.assertIn("YNLQ-2024-SG-1-01-001-SY008", rendered)
        self.assertNotIn(">01<", rendered)
        self.assertNotIn(">08<", rendered)
        self.assertIn("★右岸Q11翼墙C30混凝土", rendered)
        first_page = rendered.split('class="page', 2)[1]
        self.assertEqual(first_page.count('class="side-row side-slip-right"'), 2)
        self.assertNotIn("side-midline", first_page)
        self.assertLess(rendered.index("<b>题名</b>"), rendered.index("<b>照片号</b>"))
        self.assertLess(rendered.index("<b>照片号</b>"), rendered.index("<b>单元工程名称</b>"))
        rendered_value = rendered.split(".slip-v {", 1)[1].split("}", 1)[0]
        self.assertNotIn("line-clamp", rendered_value)
        self.assertNotIn("ellipsis", rendered_value)
        self.assertNotIn("border-bottom", rendered_value)
        self.assertNotIn("<b>说明</b>", rendered)
        self.assertNotIn("<b>修筑</b>", rendered)
        self.assertNotIn("slip-build", rendered)
        self.assertNotIn("钢筋笼安装", rendered)
        self.assertIn("阀门井", rendered)
        self.assertIn("2023.11.3", rendered)
        self.assertIn("姜伟", rendered)
        self.assertIn("北陈村", rendered)
        self.assertIn("word-break: break-all;", rendered)
        self.assertIn("height: 248mm;", rendered)
        self.assertIn("object-fit: cover;", rendered)
        rendered_slip = rendered.split(".slip-row {", 1)[1].split("}", 1)[0]
        self.assertIn("border-bottom: 1px solid #111;", rendered_slip)
        self.assertIn("font-size: 7.5pt;", rendered_slip)
        rendered_value = rendered.split(".slip-v {", 1)[1].split("}", 1)[0]
        self.assertNotIn("border-bottom", rendered_value)
        self.assertNotIn("text-decoration", rendered_value)
        self.assertIn("--photo-w: 127", rendered)
        self.assertIn("--photo-h: 89", rendered)
        self.assertNotIn("side_page_h - 1", rendered)
        self.assertNotIn("装订边25mm", rendered)
        kept = self.appmod._normalize_engineering_settings({
            "print_slip_side": "left",
            "last_print_settings": {"style": "sidelabel", "slip_side": "left", "page_size": "2", "unknown": "drop"},
        })
        self.assertEqual(kept["print_slip_side"], "left")
        self.assertEqual(kept["last_print_settings"].get("slip_side"), "left")
        self.assertEqual(kept["last_print_settings"].get("style"), "sidelabel")
        self.assertNotIn("unknown", kept["last_print_settings"])

    def test_factory_print_margins_are_20mm_and_keep_hand_edited_values(self):
        fresh = self.appmod._normalize_engineering_settings({})
        for key in (
            "print_margin_top_mm",
            "print_margin_right_mm",
            "print_margin_bottom_mm",
            "print_margin_left_mm",
        ):
            self.assertEqual(fresh[key], 20.0)
        self.assertEqual(fresh["print_margin_schema_version"], 2)
        legacy = self.appmod._normalize_engineering_settings({
            "print_margin_top_mm": 6,
            "print_margin_right_mm": 6.0,
            "print_margin_bottom_mm": 5,
            "print_margin_left_mm": "5",
            "last_print_settings": {
                "style": "four",
                "margin_top_mm": "6",
                "margin_right_mm": "5",
                "margin_bottom_mm": "8",
                "margin_left_mm": "12",
            },
        })
        self.assertEqual(legacy["print_margin_top_mm"], 20.0)
        self.assertEqual(legacy["print_margin_right_mm"], 20.0)
        self.assertEqual(legacy["print_margin_bottom_mm"], 20.0)
        self.assertEqual(legacy["print_margin_left_mm"], 20.0)
        self.assertEqual(legacy["last_print_settings"]["margin_top_mm"], "20")
        self.assertEqual(legacy["last_print_settings"]["margin_right_mm"], "20")
        self.assertEqual(legacy["last_print_settings"]["margin_bottom_mm"], "8")
        self.assertEqual(legacy["last_print_settings"]["margin_left_mm"], "12")
        custom = self.appmod._normalize_engineering_settings({
            "print_margin_top_mm": 12,
            "print_margin_right_mm": 8,
            "print_margin_bottom_mm": 0,
            "print_margin_left_mm": 15,
        })
        self.assertEqual(custom["print_margin_top_mm"], 12.0)
        self.assertEqual(custom["print_margin_right_mm"], 8.0)
        self.assertEqual(custom["print_margin_bottom_mm"], 0.0)
        self.assertEqual(custom["print_margin_left_mm"], 15.0)
        kept = self.appmod._normalize_engineering_settings({
            "print_margin_top_mm": 6,
            "print_margin_right_mm": 6,
            "print_margin_bottom_mm": 6,
            "print_margin_left_mm": 6,
            "print_margin_schema_version": 2,
        })
        self.assertEqual(kept["print_margin_top_mm"], 6.0)
        for style_name in ("one", "two", "four", "default", "portrait2", "landscape2", "single"):
            style = self.appmod.PRINT_STYLE_DEFAULTS[style_name]
            for key in (
                "print_margin_top_mm",
                "print_margin_right_mm",
                "print_margin_bottom_mm",
                "print_margin_left_mm",
            ):
                self.assertEqual(style[key], 20.0, style_name)
        self.assertEqual(self.appmod.SIDE_LABEL_MARGIN_MM, 8.0)
        self.assertEqual(self.appmod.SIDE_LABEL_SEPARATOR_MM, 2.0)
        defaults = self.appmod._normalize_engineering_settings({})
        with mock.patch.object(self.appmod, "read_engineering_settings", return_value=defaults):
            with self.appmod.app.test_request_context("/?style=custom"):
                custom_settings = self.appmod.print_settings_from_request()
            for key in (
                "print_margin_top_mm",
                "print_margin_right_mm",
                "print_margin_bottom_mm",
                "print_margin_left_mm",
            ):
                self.assertEqual(custom_settings[key], 20.0)
            with self.appmod.app.test_request_context("/?style=sidelabel"):
                side_settings = self.appmod.print_settings_from_request()
                self.assertEqual(self.appmod.print_layout_from_request(), "portrait")
                self.assertEqual(self.appmod.print_page_size_from_request(), 2)
        for key in (
            "print_margin_top_mm",
            "print_margin_right_mm",
            "print_margin_bottom_mm",
            "print_margin_left_mm",
        ):
            self.assertEqual(side_settings[key], 8.0)

    def test_side_label_can_sit_on_either_side_of_the_photo(self):
        photos = self.photos(2)
        photos[0].update({"id": "LEFT-SY001", "title": "左签照片", "url": "/photos/left.jpg", "photo_date": "2026-09-13"})
        photos[1].update({"id": "LEFT-SY002", "title": "第二张", "url": "/photos/right.jpg", "photo_date": "2026-09-14"})
        with self.appmod.app.test_request_context("/?style=sidelabel&slip_side=left&image_fit=contain"):
            settings = self.appmod.print_settings_from_request()
        self.assertEqual(settings["print_slip_side"], "left")
        self.assertEqual(settings["print_image_fit"], "cover")
        with mock.patch.object(self.appmod, "current_engineering_project", return_value={"location": "北陈村"}):
            pages = self.appmod.layout_side_label_pages(photos, {"source_fields": {"单元工程名称": "翼墙"}}, settings)
        self.assertEqual(len(pages), 1)
        self.assertEqual(len(pages[0]), 2)
        self.assertTrue(all(item["_caption_position"] == "left" for item in pages[0]))
        self.assertAlmostEqual(pages[0][1]["_top"] - (pages[0][0]["_top"] + pages[0][0]["_h"]), 2.0)
        with self.appmod.app.test_request_context("/?style=sidelabel&slip_side=left"):
            rendered = self.appmod.render_template(
                "print.html",
                project={"project_code": "P", "project_name": "工程", "code": "P", "name": "工程"},
                photos=photos,
                project_groups=[{"level": "", "pages": [{"unit_name": "单元", "items": pages[0], "print_page_number": 1}]}],
                category="construction",
                category_label="施工单元影像",
                print_layout="portrait",
                print_page_size=2,
                print_settings=settings,
                watermark_text="",
            )
        self.assertEqual(rendered.count('class="side-row side-slip-left"'), 2)
        self.assertNotIn('class="side-row side-slip-right"', rendered)
        self.assertNotIn("side-midline", rendered)
        self.assertIn("object-fit: cover", rendered)
        self.assertIn("side-slip-left .side-slip { order: -1; }", rendered)
        self.assertIn("LEFT-SY001", rendered)
        self.assertIn("LEFT-SY002", rendered)


if __name__ == "__main__":
    unittest.main()
