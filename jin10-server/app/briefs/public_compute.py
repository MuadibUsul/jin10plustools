"""Read only visible summary cards and history tables on Silicon Data's public site.

Used by a guarded production job or a scheduled data-reconciliation job. It does
not query portal pages, private endpoints, embedded Next.js data, or chart APIs.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.robotparser import RobotFileParser

import httpx
from lxml import html

ORIGIN = 'https://www.silicondata.com'
ROBOT = ORIGIN + '/robots.txt'
USER_AGENT = 'PLUSBriefFetch/1.0 (visible public summary reader)'
MAX_HTML = 750_000
MAX_ROBOTS = 30_000
PAGES = {
    'token_cost': {'token': 'llm-token-expenditure-index'},
    'gpu_rental': {'a100': 'a100', 'h100': 'h100', 'b200': 'b200'},
}
HEADINGS = {
    'token': 'LLM Token Expenditure Index',
    'a100': 'A100 Rental Price Index',
    'h100': 'H100 Rental Price Index',
    'b200': 'B200 Rental Price Index',
}
UNITS = {'token': 'USD / M tokens', 'a100': 'USD / GPU-hour',
         'h100': 'USD / GPU-hour', 'b200': 'USD / GPU-hour'}
DATE = re.compile(r'^As of ([A-Za-z]+ \d{1,2}, \d{4})$')
WEEK = re.compile(r'^(\d+(?:\.\d+)?)% \(7D\)$')


def _bounded(client: httpx.Client, url: str, limit: int) -> bytes:
    try:
        with client.stream('GET', url) as response:
            if response.status_code in (403, 429):
                raise ValueError('来源网站拒绝本次访问，请稍后由编辑重试；不会自动重试或绕过限制')
            if response.status_code != 200:
                raise ValueError(f'来源网页暂不可用（HTTP {response.status_code}）')
            if url != ROBOT and 'text/html' not in response.headers.get('content-type', ''):
                raise ValueError('来源网页返回格式已变化')
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > limit:
                    raise ValueError('来源网页大小超出读取限制')
                chunks.append(chunk)
            return b''.join(chunks)
    except httpx.HTTPError:
        raise ValueError('来源网页暂时无法访问，请稍后重试') from None


def _history_prices(tree, metric: str) -> dict[date, Decimal]:
    """Read the one visible daily price table, rejecting ambiguous rows."""
    tables = []
    for table in tree.xpath('//table'):
        headings = [re.sub(r'\s+', ' ', ''.join(node.itertext())).strip()
                    for node in table.xpath('./thead/tr/th')]
        expected='Price (USD / M tokens)' if metric=='token' else 'Price (USD /hr)'
        if headings == ['Date', expected]:
            tables.append(table)
    if len(tables) != 1:
        raise ValueError(f'{metric}网页没有唯一的可见历史价格表')
    prices: dict[date, Decimal] = {}
    for row in tables[0].xpath('./tbody/tr'):
        cells = row.xpath('./th|./td')
        if len(cells) != 2 or cells[0].tag != 'th' or cells[1].tag != 'td':
            raise ValueError(f'{metric}网页历史价格表结构已变化')
        label = re.sub(r'\s+', ' ', ''.join(cells[0].itertext())).strip()
        value = re.sub(r'\s+', ' ', ''.join(cells[1].itertext())).strip()
        try:
            day = datetime.strptime(label, '%b %d, %Y').date()
            price = Decimal(value)
        except (ValueError, InvalidOperation):
            raise ValueError(f'{metric}网页历史价格无法核对') from None
        if day in prices or not price.is_finite() or price <= 0 or price >= 1000000:
            raise ValueError(f'{metric}网页历史价格重复或无效')
        prices[day] = price
    return prices


def _parse(raw: bytes, metric: str, url: str, today: date,
           target_date: date | None = None,allow_missing_week=False) -> dict:
    try:
        tree = html.fromstring(raw)
        headings = [' '.join(node.itertext()).strip() for node in tree.xpath('//h1')]
        if not any(HEADINGS[metric] in heading for heading in headings):
            raise ValueError('来源网页指标身份不匹配')
        candidates = [node for node in tree.xpath('//p')
                      if DATE.fullmatch(' '.join(node.itertext()).strip())]
        if len(candidates) != 1:
            raise ValueError('来源网页没有唯一可见的指标日期')
        date_node = candidates[0]
        source_day = datetime.strptime(DATE.fullmatch(' '.join(date_node.itertext()).strip()).group(1),
                                       '%b %d, %Y').date()
        if source_day > today:
            raise ValueError('来源网页展示了未来数据日')
        card = date_node.getparent()
        # The price, unit and 7D change must be siblings of the visible date.
        cards = card.xpath('./div')
        if len(cards) != 2:
            raise ValueError('来源网页价格卡结构已变化')
        price_parts = [' '.join(p.itertext()).strip() for p in cards[0].xpath('./p')]
        if len(price_parts) != 2 or price_parts[1] != UNITS[metric]:
            raise ValueError('来源网页价格单位或结构不匹配')
        price = Decimal(price_parts[0])
        if not price.is_finite() or price <= 0 or price >= 1000000:
            raise ValueError('来源网页价格无效')
        week_parts = [' '.join(p.itertext()).strip() for p in cards[1].xpath('./p')]
        matched = WEEK.fullmatch(week_parts[0]) if len(week_parts) == 1 else None
        if matched is None:
            raise ValueError('来源网页七日变化格式已变化')
        change = Decimal(matched.group(1))
        if not change.is_finite() or change > 1000:
            raise ValueError('来源网页七日变化无效')
        arrows = cards[1].xpath('./svg[contains(@class, "rotate-180")]')
        base_arrow = cards[1].xpath('./svg/path[@d="M4 12 0.5 6.8h2.3V0h2.4v6.8h2.3Z"]')
        if len(base_arrow) != 1 or len(cards[1].xpath('./svg')) != 1:
            raise ValueError('来源网页涨跌方向无法核对')
        direction = 'flat' if change == 0 else 'up' if arrows else 'down'
        signed = change if direction != 'down' else -change
        reading = {'metric': metric, 'date': source_day.isoformat(),
                'price': format(price, 'f'),
                'precision': max(0, -price.as_tuple().exponent),
                'week_change_pct': format(signed, 'f'),
                'week_direction': direction, 'source_url': url,
                'source_status': 'public_summary', 'week_change_source': 'card'}
        if target_date is None or target_date == source_day:
            return reading
        if source_day < target_date:
            if allow_missing_week:return reading
            raise ValueError(f'{metric}公开卡片仅更新到{source_day}，缺少目标数据日{target_date}')
        history = _history_prices(tree, metric)
        baseline_day = target_date - timedelta(days=7)
        if target_date not in history:
            if allow_missing_week:return reading
            raise ValueError(f'{metric}网页历史表缺少{target_date}或七日前{baseline_day}的价格')
        if baseline_day not in history:
            if allow_missing_week:
                target_price=history[target_date]
                return {**reading,'date':target_date.isoformat(),'price':str(target_price),
                    'precision':max(0,-target_price.as_tuple().exponent),'week_change_pct':None,
                    'week_direction':None,'source_status':'public_history','week_change_source':'visible_history'}
            raise ValueError(f'{metric}网页历史表缺少{target_date}或七日前{baseline_day}的价格')
        target_price, baseline = history[target_date], history[baseline_day]
        change = ((target_price / baseline - 1) * 100).quantize(
            Decimal('0.1'), rounding=ROUND_HALF_UP)
        return {**reading, 'date': target_date.isoformat(),
                'price': format(target_price, 'f'),
                'precision': max(0, -target_price.as_tuple().exponent),
                'week_change_pct': format(change, 'f'),
                'week_direction': 'up' if change > 0 else 'down' if change < 0 else 'flat',
                'source_status': 'public_history', 'week_change_source': 'visible_history',
                'week_baseline_date': baseline_day.isoformat(),
                'week_baseline_price': format(baseline, 'f')}
    except (InvalidOperation, UnicodeError, OverflowError, ValueError) as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError('来源网页可见数字无法核对') from None


def fetch_visible(category: str, *, today: date | None = None,
                  target_date: date | None = None,
                  client: httpx.Client | None = None,allow_missing_week=False,on_page=None) -> dict:
    """One robots read and one GET per relevant visible page; never retry."""
    if category not in PAGES:
        raise ValueError('仅AI算力CPI和AI景气度指标支持公开页面读取')
    today = today or datetime.now(timezone.utc).date()
    if target_date is not None and (category != 'gpu_rental' or target_date > today):
        raise ValueError('GPU目标数据日无效')
    owned_client = client is None
    if client is None:
        client = httpx.Client(timeout=15, follow_redirects=False,
                              headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'})
    try:
        robots = _bounded(client, ROBOT, MAX_ROBOTS).decode('utf-8-sig')
        if not re.search(r'(?im)^user-agent\s*:', robots):
            raise ValueError('来源网站robots规则无法核对，本次停止读取')
        parser = RobotFileParser()
        parser.parse(robots.splitlines())
        readings = []; histories={}; history_errors={}
        for metric, slug in PAGES[category].items():
            url = f'{ORIGIN}/products/silicon-index/{slug}'
            if not parser.can_fetch(USER_AGENT, url):
                raise ValueError('来源网站robots规则不允许读取该页面')
            raw=_bounded(client, url, MAX_HTML)
            readings.append(_parse(raw, metric, url, today,
                                   target_date=target_date,allow_missing_week=allow_missing_week))
            if category in PAGES:
                try:
                    prices=_history_prices(html.fromstring(raw),metric)
                    if any(day>today for day in prices):raise ValueError('历史表出现未来日期')
                    histories[metric]=[{'date':day.isoformat(),'price':str(value)}
                                       for day,value in sorted(prices.items()) if day.isoformat()<=readings[-1]['date']]
                except ValueError as exc:history_errors[metric]=str(exc)
            if on_page:on_page(metric,readings[-1],histories.get(metric,[]))
        source_day=readings[0]['date']
        if category == 'gpu_rental' and len({row['date'] for row in readings}) != 1:
            if not allow_missing_week:raise ValueError('三张GPU公开卡片的数据日不一致，本次不生成稿件')
            source_day=max(row['date'] for row in readings)
            # Still retain each actual historical price independently. There is
            # no fabricated three-card current observation when dates disagree.
            readings=[]
        return {'category': category, 'data_date': source_day,
                'captured_at': datetime.now(timezone.utc).isoformat(), 'readings': readings,
                'history':histories,'history_errors':history_errors}
    finally:
        if owned_client:
            client.close()
