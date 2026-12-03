import json
import re
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "card-catalog.js"
OUTPUT = ROOT / "new-card-candidates.json"
METADATA_OUTPUT = ROOT / "card-metadata.json"

# 弾のIDは公式サイト側で追加されるため、固定リストではなく
# カードリスト画面の「弾数」プルダウンから毎回取得する。
CARD_LIST_BASE_URL = "https://dcd.aikatsu.com/encore/cardlist/"
FALLBACK_SERIES = {
    "629001": "1弾",
    "629002": "2弾",
    "629901": "プロモーションカード",
}
NEWS_INDEX_URL = "https://dcd.aikatsu.com/encore/news/"

# E1-01_PR / EP-042_PR / EP-042 PR などの表記ゆれに対応
CARD_PATTERN = re.compile(
    r"(?<![A-Z0-9])((?:EP-\d{3}|E\d+-\d{2}|P\d+-\d{2}|\d+-\d{2}))\s*[_-]?\s*(ER|PR|R|N)(?![A-Z])",
    re.IGNORECASE,
)
NEWS_LINK_PATTERN = re.compile(r"href=[\"']([^\"']*/news/\d+\.php[^\"']*)[\"']", re.IGNORECASE)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        value = " ".join(data.split())
        if value:
            self.parts.append(value)


def fetch(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; AikatsuCardListChecker/1.1)"},
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def plain_text(html):
    parser = TextExtractor()
    parser.feed(html)
    return " ".join(parser.parts)


def normalize_card_number(match):
    prefix = match.group(1).upper()
    rarity = match.group(2).upper()
    return f"{prefix}_{rarity}"


def discover_card_list_urls(errors):
    """公式カードリストの弾数選択肢を読み取り、新しい弾を自動発見する。"""
    urls = {}
    try:
        html = fetch(CARD_LIST_BASE_URL)
        # selectの属性順や改行に依存しないよう、option単位で解析する。
        for option in re.finditer(r"<option\b([^>]*)>(.*?)</option>", html, re.I | re.S):
            attrs, label_html = option.groups()
            value_match = re.search(r"\bvalue\s*=\s*['\"]?(\d+)['\"]?", attrs, re.I)
            if not value_match:
                continue
            series_id = value_match.group(1)
            label = re.sub(r"<[^>]+>", " ", label_html)
            label = " ".join(label.split())
            if re.search(r"\d+\s*弾|プロモーション", label):
                urls[series_id] = (label, f"{CARD_LIST_BASE_URL}?search=true&series={series_id}&display=1&sort=1")
        # option以外のボタン・リンクでシリーズを切り替えるサイト構造にも対応。
        for match in re.finditer(r"series=(\d+)", html, re.I):
            series_id = match.group(1)
            if series_id in urls:
                continue
            context = html[max(0, match.start() - 350):match.end() + 350]
            labels = re.findall(r">([^<>]{1,40})<", context)
            label = next((" ".join(x.split()) for x in labels if re.search(r"\d+\s*弾|プロモーション", x)), "")
            if label:
                urls[series_id] = (label, f"{CARD_LIST_BASE_URL}?search=true&series={series_id}&display=1&sort=1")
    except Exception as exc:
        errors.append(f"公式サイトから弾一覧を取得できませんでした: {exc}")

    # 公式サイトの一時的な構造変更・通信失敗時にも既知シリーズの確認は継続。
    for series_id, label in FALLBACK_SERIES.items():
        urls.setdefault(series_id, (label, f"{CARD_LIST_BASE_URL}?search=true&series={series_id}&display=1&sort=1"))
    return urls


def series_details(number, discovered_label=""):
    match = re.match(r"^E(\d+)-", number, re.I)
    if match:
        return f"{int(match.group(1))}弾", "通常カード"
    if number.startswith("EP-"):
        return "プロモーション", "プロモーションカード"
    if discovered_label and "プロモーション" in discovered_label:
        return "プロモーション", "プロモーションカード"
    return discovered_label, "通常カード" if discovered_label else "新カード（分類確認待ち）"


def metadata_for(number, source, surrounding_text="", discovered_label=""):
    rarity = number.rsplit("_", 1)[-1]
    series, catalog_group = series_details(number, discovered_label)
    item = {
        "cardNumber": number,
        "rarity": rarity,
        "series": series,
        "catalogGroup": catalog_group,
        "source": source,
    }

    # 公式ニュース本文に「EP-042 PR カード名」のような記載があれば名前も候補に入れる。
    if surrounding_text:
        escaped = re.escape(number.rsplit("_", 1)[0]).replace(r"\-", r"[-‐－ー]")
        name_match = re.search(
            escaped + r"\s*[_-]?\s*" + re.escape(rarity) + r"\s+([ぁ-んァ-ヶ一-龠ーA-Za-z0-9！!・（）()ー]+)",
            surrounding_text,
        )
        if name_match:
            name = name_match.group(1).strip(" ・:：、。")
            if name and name not in {"表面", "裏面", "カード"}:
                item["name"] = name
    return item


def collect_from_page(url, source, found, errors, expect_cards=False, discovered_label=""):
    try:
        html = fetch(url)
        text = plain_text(html)
        matches = list(CARD_PATTERN.finditer(text))
        context_text = text
        if not matches:
            matches = list(CARD_PATTERN.finditer(html))
            context_text = ""
        for match in matches:
            number = normalize_card_number(match)
            start = max(0, match.start() - 80)
            end = min(len(context_text), match.end() + 140)
            candidate = metadata_for(number, source, context_text[start:end], discovered_label)
            # 同じカードがカードリストとニュースの両方に出る場合は、
            # 公式カードリスト由来の弾・分類情報をニュース由来の暫定情報で消さない。
            previous = found.get(number, {})
            if previous:
                merged = dict(previous)
                if source == "公式カードリスト" or source == "公式プロモーションカードリスト":
                    merged.update({k: v for k, v in candidate.items() if v not in (None, "")})
                else:
                    for key, value in candidate.items():
                        if merged.get(key) in (None, "") and value not in (None, ""):
                            merged[key] = value
                found[number] = merged
            else:
                found[number] = candidate
        if expect_cards and not matches:
            errors.append(f"カード番号を読み取れませんでした: {url}")
    except Exception as exc:
        errors.append(f"{url}: {exc}")


def main():
    if not CATALOG.exists():
        raise FileNotFoundError(f"カードカタログが見つかりません: {CATALOG}")

    catalog_text = CATALOG.read_text(encoding="utf-8")
    known = set(re.findall(r'"cardNumber"\s*:\s*"([^"]+)"', catalog_text))
    found = {}
    errors = []

    # 公式サイトの弾数プルダウンから全シリーズを発見して巡回する。
    # 新しい弾が追加されても、シリーズIDをコードへ手入力する必要はない。
    series_urls = discover_card_list_urls(errors)
    for series_id, (label, url) in series_urls.items():
        source = "公式プロモーションカードリスト" if "プロモーション" in label else "公式カードリスト"
        collect_from_page(url, source, found, errors, expect_cards=True, discovered_label=label)

    # 公式ニュース本文にもカード番号が記載されることがあるため、最新記事も確認
    try:
        news_html = fetch(NEWS_INDEX_URL)
        news_urls = []
        for href in NEWS_LINK_PATTERN.findall(news_html):
            if href.startswith("http"):
                url = href
            else:
                url = "https://dcd.aikatsu.com" + (href if href.startswith("/") else "/" + href)
            if url not in news_urls:
                news_urls.append(url)
        for url in news_urls[:30]:
            collect_from_page(url, "公式ニュース", found, errors, expect_cards=False)
    except Exception as exc:
        errors.append(f"公式ニュース一覧を確認できませんでした: {exc}")

    # カタログに登録済みの番号は候補にしない。既存候補は登録されるまで保持する。
    candidates = {number: item for number, item in found.items() if number not in known}
    if OUTPUT.exists():
        try:
            previous = json.loads(OUTPUT.read_text(encoding="utf-8"))
        except Exception:
            previous = {}
        for item in previous.get("candidates", []):
            number = item.get("cardNumber")
            if number and number not in known:
                if number in candidates:
                    for key, value in item.items():
                        if not candidates[number].get(key) and value:
                            candidates[number][key] = value
                else:
                    candidates[number] = item

    checked_at = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M")
    result = {
        "checkedAt": checked_at,
        "source": NEWS_INDEX_URL,
        "candidates": sorted(candidates.values(), key=lambda x: x["cardNumber"]),
        "checkWarnings": errors,
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 元のカード図鑑（card-catalog.js）の名前・ブランド等を読み込み、
    # 自動検出データと統合してアプリへ渡す。
    catalog_source = CATALOG.read_text(encoding="utf-8")
    catalog_json = catalog_source.split("=", 1)[1].strip().rstrip(";").strip()
    catalog_items = json.loads(catalog_json)
    catalog_by_number = {item["cardNumber"]: item for item in catalog_items}
    metadata_cards = []
    for number, item in found.items():
        merged = dict(item)
        details = fetch_card_details(number, errors)
        for key in ("name", "brand"):
            if not merged.get(key) and details.get(key):
                merged[key] = details[key]
        # カタログに手入力された名前・ブランド等は自動取得結果で上書きしない。
        for key, value in catalog_by_number.get(number, {}).items():
            if value not in (None, ""):
                merged[key] = value
        # カード番号・公式シリーズ分類・レアリティは検出結果を採用する。
        for key in ("cardNumber", "series", "rarity", "catalogGroup"):
            if item.get(key) not in (None, ""):
                merged[key] = item[key]
        metadata_cards.append(merged)
    for number, item in catalog_by_number.items():
        if number not in found:
            metadata_cards.append(dict(item))
    metadata_result = {
        "checkedAt": checked_at,
        "cards": sorted(metadata_cards, key=lambda x: x["cardNumber"]),
    }
    METADATA_OUTPUT.write_text(json.dumps(metadata_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"検出候補: {len(result['candidates'])}件 / メタデータ対象: {len(metadata_result['cards'])}件 / 取得・検出警告: {len(errors)}件")
    if errors:
        print("警告: 一部の公式ページを確認できていません。")

def fetch_card_details(number, errors):
    """カード番号からカード名とブランドを取得する。"""
    url = f"https://card-search.com/aikatsu-encore/cards/{number}"

    try:
        html = fetch(url)
        name_match = re.search(
            r"<h1[^>]*>(.*?)</h1>",
            html,
            re.I | re.S,
        )

        if not name_match:
            return {}

        name = re.sub(r"<[^>]+>", "", name_match.group(1))
        name = " ".join(name.split())

        text = plain_text(html)

        brands = [
            "Angely Sugar",
            "Dreamy Crown",
            "Maple Ribbon",
            "FUTURING GIRL",
            "SPICY AGEHA",
            "HAPPY RAINBOW",
            "LoLi GoThiC",
        ]

        result = {"name": name}

        for brand in brands:
            if brand.lower() in text.lower():
                result["brand"] = brand
                break

        return result

    except Exception as exc:
        errors.append(f"カード情報取得失敗 {number}: {exc}")
        return {}
if __name__ == "__main__":
    main()
