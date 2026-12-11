import unittest

from scripts.build_fpk import bump_version, png_icon, versioned_app_asset
from pathlib import Path


class BuildVersionTests(unittest.TestCase):
    def test_subscription_sidebar_supports_drag_sorting_and_persistence(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        backend = (root / "app/bin/app.py").read_text(encoding="utf-8")
        self.assertIn('id="subscription-menu"', html)
        self.assertIn('row.draggable = true', script)
        self.assertIn('api("/api/subscriptions/order"', script)
        self.assertIn("/api/subscriptions/order", backend)
        self.assertIn(".subscription-nav-row.dragging", css)

    def test_header_uses_the_supplied_application_icon(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        icon = root / "app/www/app-icon.png"
        self.assertIn('class="brand-mark" src="app-icon.png" alt=""', html)
        self.assertTrue(icon.is_file())
        self.assertTrue(icon.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_mobile_subscription_picker_uses_theme_aware_dialog(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn('id="mobile-subscription-picker" class="mobile-subscription-picker" type="button"', html)
        self.assertIn('id="mobile-subscription-dialog"', html)
        self.assertNotIn('<select id="mobile-subscription-picker"', html)
        self.assertIn('mobileSubscriptionDialog.showModal()', script)
        self.assertIn(".mobile-subscription-option.selected", css)
        self.assertIn("background: var(--surface, #fff)", css)

    def test_logs_load_older_pages_when_scrolled_to_the_bottom(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn('id="log-history-status"', html)
        self.assertNotIn('id="load-older-logs"', html)
        self.assertIn('$("#log-list").addEventListener("scroll"', script)
        self.assertIn("list.scrollTop + list.clientHeight >= list.scrollHeight - 96", script)
        self.assertIn("已加载全部日志", script)

    def test_build_increments_only_patch_version(self):
        self.assertEqual(bump_version("1.0.0"), "1.0.1")
        self.assertEqual(bump_version("2.4.19"), "2.4.20")

    def test_build_carries_each_hundred_patch_versions_into_minor(self):
        self.assertEqual(bump_version("1.0.99"), "1.1.0")
        self.assertEqual(bump_version("1.0.100"), "1.1.1")
        self.assertEqual(bump_version("1.0.115"), "1.1.16")
        self.assertEqual(bump_version("1.1.199"), "1.3.0")

    def test_build_rejects_non_semantic_versions(self):
        with self.assertRaises(ValueError):
            bump_version("1.0")

    def test_build_injects_package_version_into_frontend_asset(self):
        source = b'export const APP_VERSION = "__APP_VERSION__";'
        self.assertEqual(
            versioned_app_asset("www/version.js", source, "1.0.101"),
            b'export const APP_VERSION = "1.0.101";',
        )
        self.assertEqual(versioned_app_asset("www/app.js", source, "1.0.101"), source)

    def test_cgi_allows_loading_version_module_imported_by_app(self):
        cgi = (Path(__file__).resolve().parents[1] / "app/ui/index.cgi").read_text(encoding="utf-8")
        self.assertIn("/version.js) FILE=\"version.js\" ;;", cgi)

    def test_cgi_serves_application_icon_as_png(self):
        cgi = (Path(__file__).resolve().parents[1] / "app/ui/index.cgi").read_text(encoding="utf-8")
        self.assertIn('/app-icon.png) FILE="app-icon.png" ;;', cgi)
        self.assertIn('*.png) CONTENT_TYPE="image/png" ;;', cgi)

    def test_cgi_serves_round_log_module_as_javascript(self):
        cgi = (Path(__file__).resolve().parents[1] / "app/ui/index.cgi").read_text(encoding="utf-8")
        self.assertIn("/log-utils.mjs) FILE=\"log-utils.mjs\" ;;", cgi)
        self.assertIn('*.js|*.mjs) CONTENT_TYPE="application/javascript; charset=utf-8" ;;', cgi)

    def test_cgi_serves_repair_status_module(self):
        cgi = (Path(__file__).resolve().parents[1] / "app/ui/index.cgi").read_text(encoding="utf-8")
        self.assertIn('/repair-status.mjs) FILE="repair-status.mjs" ;;', cgi)

    def test_actress_workspace_is_navigable_and_posts_manual_names(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        dashboard = html.index('data-view="all"')
        actresses = html.index('data-view="actresses"')
        self.assertLess(dashboard, actresses)
        self.assertIn('id="actresses-view"', html)
        self.assertIn('id="actress-body"', html)
        self.assertIn('api(`/api/actresses?${params}`)', script)
        self.assertIn('api("/api/actresses/names")', script)
        self.assertIn('api("/api/actresses/add"', script)
        self.assertIn('api("/api/actresses/merge"', script)
        self.assertIn("actress-mteam-search", script)
        self.assertIn("browse/adult?keyword=", script)
        self.assertIn('search_keywords: keywordsToSave', script)
        self.assertIn('event.key === "Enter" || event.key === ","', script)
        self.assertIn("${actress.source_name}（${chineseName}）", script)
        self.assertIn('if (activeView === "actresses") renderActresses();', script)
        self.assertIn('method: "POST"', script)
        self.assertIn('source_name: sourceName, chinese_name: chineseName', script)

    def test_actress_input_drafts_survive_refresh_and_polling_is_throttled(self):
        script = (Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn("const actressDrafts = new Map();", script)
        self.assertIn("actressDrafts.set(actress.source_name, input.value)", script)
        self.assertIn("actressDrafts.has(actress.source_name)", script)
        self.assertIn("Date.now() - lastActressesRefresh >= 60000", script)

    def test_local_video_rows_render_hardlink_badge(self):
        script = (Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn('file.hardlink_count > 1', script)
        self.assertIn('marker.textContent = "硬链接"', script)
        self.assertIn('hardlinks`', script)
        self.assertIn("positionHardlinkPreview", script)
        css = (Path(__file__).resolve().parents[1] / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn(".version-markers .video-refresh, .version-markers .subtitle-marker", css)
        html = (Path(__file__).resolve().parents[1] / "app/www/index.html").read_text(encoding="utf-8")
        self.assertIn('id="log-category-filter"', html)
        self.assertIn('id="log-keyword"', html)
        self.assertIn('id="clear-log-keyword"', html)
        self.assertIn('id="existing-keyword"', html)
        self.assertIn('id="clear-existing-keyword"', html)

    def test_unbound_local_versions_offer_manual_mteam_id_binding(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        backend = (root / "app/bin/app.py").read_text(encoding="utf-8")
        self.assertIn('if (!file.mteam_id)', script)
        self.assertIn('makeButton("绑定 ID", "mteam-bind-marker"', script)
        self.assertIn("/bind-mteam-id", script)
        self.assertIn("bind_subscription_video_mteam_id(", backend)
        self.assertIn('previous.get("id_source") == "manual"', backend)
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn(".version-markers .mteam-bind-marker", css)

    def test_uncensored_filter_settings_and_subscription_toggle_are_exposed(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        backend = (root / "app/bin/app.py").read_text(encoding="utf-8")
        self.assertIn('id="uncensored-keyword-tags"', html)
        self.assertIn('id="uncensored-only" type="checkbox" checked', html)
        self.assertIn("uncensored_keywords: [...uncensoredKeywords", script)
        self.assertIn('$("#uncensored-only").checked = item?.uncensored_only !== false', script)
        self.assertIn('$("#uncensored-only").checked', script)
        self.assertIn('candidate.get("labels_new", [])', backend)
        self.assertIn('f"{small_descr}\\n{descr}"', backend)
        self.assertIn("def strip_legacy_ltx_suffix", backend)
        self.assertIn("const searchKeyword = actress.chinese_name?.trim() || canonicalName;", script)

    def test_desktop_video_refresh_and_nfo_actions_follow_the_version_link(self):
        css = (Path(__file__).resolve().parents[1] / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn("@media (min-width: 601px)", css)
        self.assertIn(".existing-section .version-row { flex-direction: column; align-items: flex-start; gap: 5px; }", css)
        self.assertIn(".subscription-view .existing-number-row .version-row { display: flex; grid-row:", css)

    def test_existing_video_cover_mode_is_global_and_mobile_uses_three_columns(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn('id="existing-view-mode"', html)
        self.assertIn('id="existing-view-mode" class="secondary existing-view-mode" type="button" aria-pressed="false"', html)
        self.assertIn('const EXISTING_VIDEO_VIEW_MODE_KEY = "avsubscribe-existing-video-view-mode"', script)
        self.assertIn('localStorage.setItem(EXISTING_VIDEO_VIEW_MODE_KEY, existingVideoViewMode)', script)
        self.assertIn('classList.toggle("cover-mode", existingVideoViewMode === "covers")', script)
        self.assertIn('setExistingVideoViewMode(existingVideoViewMode === "list" ? "covers" : "list")', script)
        self.assertIn("galleryThumbnail(item, selectedSubscriptionId)", script)
        self.assertIn('repeat(3, minmax(0, 1fr))', css)
        self.assertIn(".existing-cover-card-title", css)

    def test_mobile_subscription_disclosure_controls_are_icon_only_and_accessible(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn('id="existing-title" class="existing-title">本地影片</h2>', html)
        self.assertIn('class="existing-header-controls"', html)
        self.assertIn('id="existing-toggle" class="secondary section-disclosure" type="button" aria-expanded="true" aria-label="收起列表"', html)
        self.assertIn('id="existing-fullscreen"', html)
        self.assertIn('id="existing-view-mode"', html)
        self.assertIn("function setExistingFullscreen(enabled)", script)
        self.assertIn('classList.toggle("existing-fullscreen-open", enabled)', script)
        self.assertIn(".existing-section.is-fullscreen #existing-toggle { display: none; }", css)
        self.assertIn(".existing-section > .section-head { align-items: center; }", css)
        self.assertIn(".existing-section.is-fullscreen .table-wrap", css)
        self.assertIn("body.log-fullscreen-open, body.existing-fullscreen-open", css)
        self.assertIn(".existing-view-mode { color: var(--text-secondary, #405654); background: var(--surface-subtle, #e6efec); }", css)
        self.assertIn('aria-label="展开详情" title="展开详情"', html)
        self.assertIn('button.setAttribute("aria-label", label)', script)

    def test_poster_watermark_settings_have_independent_default_on_toggles(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "app/www/index.html").read_text(encoding="utf-8")
        script = (root / "app/www/app.js").read_text(encoding="utf-8")
        css = (root / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn('id="poster-language-watermark" type="checkbox" checked', html)
        self.assertIn('id="poster-resolution-watermark" type="checkbox" checked', html)
        self.assertIn('id="poster-year-watermark" type="checkbox" checked', html)
        self.assertIn('settings.poster_language_watermark !== false', script)
        self.assertIn('settings.poster_resolution_watermark !== false', script)
        self.assertIn('settings.poster_year_watermark !== false', script)
        self.assertIn('poster_language_watermark: $("#poster-language-watermark").checked', script)
        self.assertIn('poster_resolution_watermark: $("#poster-resolution-watermark").checked', script)
        self.assertIn('poster_year_watermark: $("#poster-year-watermark").checked', script)
        for category in ("language", "resolution", "year"):
            self.assertIn(f'id="poster-{category}-watermark-position"', html)
        for position in ("top_left", "top_right", "bottom_left", "bottom_right"):
            self.assertIn(f'<option value="{position}">', html)
        self.assertIn('settings.poster_language_watermark_position || settings.poster_watermark_position || "top_left"', script)
        self.assertIn('poster_language_watermark_position: $("#poster-language-watermark-position").value', script)
        self.assertIn('poster_resolution_watermark_position: $("#poster-resolution-watermark-position").value', script)
        self.assertIn('poster_year_watermark_position: $("#poster-year-watermark-position").value', script)
        self.assertIn("function renderPosterWatermarkPreview()", script)
        self.assertIn('$("#poster-watermark-controls").addEventListener("change", renderPosterWatermarkPreview)', script)
        self.assertIn('class="poster-watermark-preview-image"', html)
        self.assertIn('src="poster-labels/preview-poster.png"', html)
        self.assertIn('id="poster-preview-resolution"', html)
        self.assertIn('alt="海报水印预览" width="379" height="538"', html)
        self.assertIn("aspect-ratio: 379 / 538", css)
        self.assertIn('class="poster-watermark-layout"', html)
        self.assertIn('id="poster-preview-language"', html)
        self.assertNotIn("/api/poster-watermark-preview", script)
        cgi = (root / "app/ui/index.cgi").read_text(encoding="utf-8")
        self.assertIn("/poster-labels/preview-poster.png", cgi)
        for label in ("embedded", "external", "4k", "1080p", "year"):
            asset = f"poster-labels/preview-badge-{label}.png"
            self.assertIn(f'src="{asset}"', html)
            self.assertIn(f"/{asset}", cgi)
            self.assertTrue((root / "app/www" / asset).is_file())

    def test_mobile_local_video_cards_use_compact_content_sized_rows(self):
        css = (Path(__file__).resolve().parents[1] / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn("grid-auto-rows: min-content; align-content: start", css)
        self.assertIn("grid-row: calc(2 * var(--file-index) + 2)", css)
        self.assertIn("grid-row: calc(2 * var(--file-index) + 1)", css)
        self.assertIn("grid-column: 1; grid-row: 1 / span 2", css)

    def test_mobile_subscription_actions_use_two_columns(self):
        css = (Path(__file__).resolve().parents[1] / "app/www/style.css").read_text(encoding="utf-8")
        self.assertIn(".subscription-view #selected-scan { grid-column: auto; order: 1", css)

    def test_subscription_search_links_are_rendered_per_keyword_below_title(self):
        script = (Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn("function subscriptionSearchKeywords(subscription)", script)
        self.assertIn('const details = [["搜索关键字", subscriptionSearchKeywords(selected)]', script)
        self.assertIn('value.className = "search-keyword-links"', script)
        self.assertNotIn('description.append(searchLink)', script)

    def test_pc_cover_hover_reuses_the_displayed_image(self):
        script = (Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn("const coverPreloads = new Map();", script)
        self.assertIn('window.matchMedia("(max-width: 600px)")', script)
        self.assertIn('thumbnail.querySelector("img")', script)
        self.assertIn('currentImage.cloneNode(true)', script)

    def test_gallery_opens_the_currently_displayed_thumbnail_first(self):
        script = (Path(__file__).resolve().parents[1] / "app/www/app.js").read_text(encoding="utf-8")
        self.assertIn("const coverUrl = (displayed && !failed.has(displayed))", script)
        self.assertIn("showCoverHoverPreview(thumbnail, [displayed, ...covers, poster]", script)

    def test_packaged_icons_use_supplied_png_assets_at_expected_sizes(self):
        for size in (64, 256):
            data = png_icon(size)
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(int.from_bytes(data[16:20], "big"), size)
            self.assertEqual(int.from_bytes(data[20:24], "big"), size)


if __name__ == "__main__":
    unittest.main()
