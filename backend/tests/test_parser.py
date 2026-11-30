import asyncio

from untils import tools


def _slot(off: bool, color_on: str = "#ffffff", color_off: str = "#ff3333") -> str:
    color = color_off if off else color_on
    return f'<td style="text-align:center; background: {color}"><a href="#">&nbsp;</a></td>'


def _page(
    days: list[tuple[str, int]],
    extra_table: bool = False,
    slots_per_day: int = 48,
    color_on: str = "#ffffff",
    color_off: str = "#ff3333",
) -> str:
    """days: [(date, shift)] - each day block gets a pattern shifted by `shift`."""
    header = "".join(f'<td colspan="{slots_per_day}"><b>{d}</b></td>' for d, _ in days)
    rows = []
    for q in range(1, 7):
        for sub in (1, 2):
            code = q * 10 + sub
            slots = "".join(
                _slot((i + code + shift) % 5 == 0, color_on=color_on, color_off=color_off)
                for _, shift in days
                for i in range(slots_per_day)
            )
            lead = f'<td rowspan="2" style="background: white">{q}</td>' if sub == 1 else ""
            rows.append(
                f'<tr>{lead}<td style="background: white">{q}.{sub}</td>'
                f'<td style="width:3pt"></td>{slots}</tr>'
            )
    pre = "<table><tr><td>banner</td></tr></table>" if extra_table else ""
    return (
        f"<html><body>{pre}<table><tr><td>wrapper</td></tr></table>"
        f'<table><tr><td rowspan="2">Черга</td><td rowspan="2">Підчерга</td>'
        f'<td style="width:3pt"></td>{header}</tr>{"".join(rows)}</table></body></html>'
    )


def _expected(code: int, shift: int) -> list[int]:
    return [1 if (i + code + shift) % 5 == 0 else 0 for i in range(48)]


def test_parse_schedule_single_day():
    res = tools.parse_schedule(_page([("22.11.2026", 0)]), "22.11.2026")
    assert res["date"] == "22.11.2026"
    assert len(res["queues"]) == 12
    for code, status in res["queues"].items():
        assert status == _expected(code, 0)


def test_parse_schedule_picks_today_when_two_days_and_extra_tables():
    html = _page([("22.11.2026", 0), ("23.11.2026", 2)], extra_table=True)
    today = tools.parse_schedule(html, "22.11.2026")
    tomorrow = tools.parse_schedule(html, "23.11.2026")
    assert all(today["queues"][c] == _expected(c, 0) for c in today["queues"])
    assert tomorrow["date"] == "23.11.2026"
    assert all(tomorrow["queues"][c] == _expected(c, 2) for c in tomorrow["queues"])


def test_parse_schedule_24_hourly_and_css_variants():
    html = _page(
        [("23.11.2026", 0)],
        slots_per_day=24,
        color_on="rgb(255, 255, 255) !important",
        color_off="#ff3333 !important",
    )
    res = tools.parse_schedule(html, "23.11.2026")
    assert res is not None
    assert len(res["queues"]) == 12
    for code, status in res["queues"].items():
        assert len(status) == 48
        expected_24 = [1 if (i + code) % 5 == 0 else 0 for i in range(24)]
        assert status == [v for v in expected_24 for _ in range(2)]


def test_parse_schedule_garbage_returns_none():
    assert tools.parse_schedule("<html><table><tr><td>x</td></tr></table></html>") is None


def test_get_schedule_falls_back_to_proxy_and_sticks(monkeypatch):
    valid_html = _page([(tools.today_str(), 0)])
    calls: list[str] = []

    async def fake_fetch(source: dict):
        calls.append(source["name"])
        if source["name"] == "direct_https":
            return None  # simulated datacenter IP block / timeout
        if source["name"] == "direct_http":
            return "<html><body>blocked</body></html>"  # HTTP 200 garbage
        if source["name"] == "jina_https":
            return valid_html
        return None

    monkeypatch.setattr(tools, "_fetch_source", fake_fetch)
    monkeypatch.setattr(tools, "_preferred_source", None)
    monkeypatch.setattr(tools, "_last_direct_probe", 0.0)

    res1 = asyncio.run(tools.get_schedule())
    assert res1 is not None
    assert len(res1["queues"]) == 12
    assert calls == ["direct_https", "direct_http", "jina_https"]
    assert tools._preferred_source == "jina_https"

    # Second call should immediately use sticky jina_https without hitting blocked direct sources.
    calls.clear()
    res2 = asyncio.run(tools.get_schedule())
    assert res2 is not None
    assert calls == ["jina_https"]


def _mixed_page(
    day_specs: list[tuple[str, int, int, int | None]],
    banner_row: str = "",
) -> str:
    """
    Build a synthetic ZTOE table where each day can have custom slot count and header colspan.
    day_specs: [(date_str, shift, actual_slots, header_colspan_or_None)]
    """
    header_cells = []
    for d, _, actual_slots, cs in day_specs:
        cs_attr = f' colspan="{cs}"' if cs is not None else ""
        header_cells.append(f"<td{cs_attr}><b>{d}</b></td>")
    header = "".join(header_cells)

    rows = []
    for q in range(1, 7):
        for sub in (1, 2):
            code = q * 10 + sub
            slots = "".join(
                _slot((i + code + shift) % 5 == 0)
                for _, shift, actual_slots, _ in day_specs
                for i in range(actual_slots)
            )
            lead = f'<td rowspan="2" style="background: white">{q}</td>' if sub == 1 else ""
            rows.append(
                f'<tr>{lead}<td style="background: white">{q}.{sub}</td>'
                f'<td style="width:3pt"></td>{slots}</tr>'
            )

    return (
        f"<html><body><table>{banner_row}"
        f'<tr><td rowspan="2">Черга</td><td rowspan="2">Підчерга</td>'
        f'<td style="width:3pt"></td>{header}</tr>{"".join(rows)}</table></body></html>'
    )


def test_parse_schedule_days_two_day_48_and_24():
    html_48 = _page([("30.11.2026", 0), ("01.12.2026", 3)], slots_per_day=48)
    days = tools.parse_schedule_days(html_48)
    assert list(days.keys()) == ["30.11.2026", "01.12.2026"]
    assert len(days["30.11.2026"]) == 12
    assert len(days["01.12.2026"]) == 12
    for code in tools.EXPECTED_QUEUES:
        assert days["30.11.2026"][code] == _expected(code, 0)
        assert days["01.12.2026"][code] == _expected(code, 3)

    html_24 = _page([("30.11.2026", 0), ("01.12.2026", 1)], slots_per_day=24)
    days_24 = tools.parse_schedule_days(html_24)
    assert list(days_24.keys()) == ["30.11.2026", "01.12.2026"]
    for d, shift in (("30.11.2026", 0), ("01.12.2026", 1)):
        assert len(days_24[d]) == 12
        for code in tools.EXPECTED_QUEUES:
            exp_24 = [1 if (i + code + shift) % 5 == 0 else 0 for i in range(24)]
            assert days_24[d][code] == [v for v in exp_24 for _ in range(2)]


def test_parse_schedule_days_mixed_48_and_24_and_banner_row():
    html = _mixed_page(
        [("30.11.2026", 0, 48, 48), ("01.12.2026", 2, 24, 24)],
        banner_row='<tr><td colspan="75">Оновлено 29.11.2026 20:00</td></tr>',
    )
    days = tools.parse_schedule_days(html)
    assert list(days.keys()) == ["30.11.2026", "01.12.2026"]
    assert days["30.11.2026"][31] == _expected(31, 0)
    exp_24 = [1 if (i + 31 + 2) % 5 == 0 else 0 for i in range(24)]
    assert days["01.12.2026"][31] == [v for v in exp_24 for _ in range(2)]


def test_parse_schedule_refuses_fallback_on_only_tomorrow_or_yesterday_page():
    only_tomorrow_html = _page([("01.12.2026", 2)])
    # Must NEVER present tomorrow's data as today!
    assert tools.parse_schedule(only_tomorrow_html, target_date="30.11.2026") is None

    yesterday_html = _page([("29.11.2026", 1)])
    assert tools.parse_schedule(yesterday_html, target_date="30.11.2026") is None


def test_only_tomorrow_page_via_get_schedule(monkeypatch):
    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")
    only_tomorrow_html = _page([("01.12.2026", 2)])

    async def fake_fetch(source: dict):
        return only_tomorrow_html

    monkeypatch.setattr(tools, "_fetch_source", fake_fetch)
    monkeypatch.setattr(tools, "_preferred_source", None)
    monkeypatch.setattr(tools, "_last_direct_probe", 0.0)

    res = asyncio.run(tools.get_schedule())
    assert res is not None
    assert res["date"] is None
    assert res["queues"] == {}
    assert list(res["days"].keys()) == ["01.12.2026"]
    assert len(res["days"]["01.12.2026"]) == 12
    assert res["days"]["01.12.2026"][31] == _expected(31, 2)


def test_malformed_tomorrow_wrong_slot_count_ignored(monkeypatch):
    monkeypatch.setattr(tools, "today_str", lambda: "30.11.2026")

    # Too few slots (30 instead of 48) with colspan=48
    html_short = _mixed_page([("30.11.2026", 0, 48, 48), ("01.12.2026", 1, 30, 48)])
    days_short = tools.filter_valid_days(tools.parse_schedule_days(html_short), today="30.11.2026")
    assert list(days_short.keys()) == ["30.11.2026"]
    assert days_short["30.11.2026"][31] == _expected(31, 0)

    # Extra slots (50 instead of 48)
    html_extra = _mixed_page([("30.11.2026", 0, 48, 48), ("01.12.2026", 1, 50, 48)])
    days_extra = tools.filter_valid_days(tools.parse_schedule_days(html_extra), today="30.11.2026")
    assert list(days_extra.keys()) == ["30.11.2026"]

    # Missing tomorrow cells completely (only 48 slots total while header claims 2 days of 48)
    html_missing = _mixed_page([("30.11.2026", 0, 48, 48), ("01.12.2026", 1, 0, 48)])
    days_missing = tools.filter_valid_days(tools.parse_schedule_days(html_missing), today="30.11.2026")
    assert list(days_missing.keys()) == ["30.11.2026"]
    assert days_missing["30.11.2026"][11] == _expected(11, 0)

    # Weird header colspan (20) + 20 slots
    html_bad_cs = _mixed_page([("30.11.2026", 0, 48, 48), ("01.12.2026", 1, 20, 20)])
    days_bad_cs = tools.filter_valid_days(tools.parse_schedule_days(html_bad_cs), today="30.11.2026")
    assert list(days_bad_cs.keys()) == ["30.11.2026"]


def test_malformed_tomorrow_incomplete_queues_ignored():
    # 11 queues have 48 slots for tomorrow, 1 queue (6.2) is truncated to 10 slots
    html = _page([("30.11.2026", 0), ("01.12.2026", 2)])
    # Truncate queue 6.2 row so its tomorrow block only has 10 slot cells
    marker = '>6.2</td><td style="width:3pt"></td>'
    idx = html.index(marker)
    row_end = html.index("</tr>", idx)
    row_slots_html = html[idx + len(marker) : row_end]
    # Keep 48 slots for today + 10 for tomorrow = 58 </td> tags
    td_parts = row_slots_html.split("</td>")
    truncated = "</td>".join(td_parts[:58]) + "</td>"
    bad_html = html[: idx + len(marker)] + truncated + html[row_end:]

    raw_days = tools.parse_schedule_days(bad_html)
    assert len(raw_days["30.11.2026"]) == 12
    assert len(raw_days["01.12.2026"]) == 11

    valid = tools.filter_valid_days(raw_days, today="30.11.2026")
    assert list(valid.keys()) == ["30.11.2026"]


def test_malformed_tomorrow_wrong_date_ignored():
    # Today + 2 (02.12.2026) must NOT be accepted as tomorrow when today is 30.11.2026
    html_plus2 = _page([("30.11.2026", 0), ("02.12.2026", 1)])
    valid_plus2 = tools.filter_valid_days(tools.parse_schedule_days(html_plus2), today="30.11.2026")
    assert list(valid_plus2.keys()) == ["30.11.2026"]

    # Yesterday + today -> yesterday ignored, today kept
    html_yest = _page([("29.11.2026", 1), ("30.11.2026", 0)])
    valid_yest = tools.filter_valid_days(tools.parse_schedule_days(html_yest), today="30.11.2026")
    assert list(valid_yest.keys()) == ["30.11.2026"]

    # Invalid calendar date (32.11.2026) ignored
    html_bad_date = _page([("30.11.2026", 0), ("32.11.2026", 1)])
    valid_bad = tools.filter_valid_days(tools.parse_schedule_days(html_bad_date), today="30.11.2026")
    assert list(valid_bad.keys()) == ["30.11.2026"]
