# -*- coding: utf-8 -*-
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Home Kakeibo System Contributors

import base64
import ast
import json
import logging
import os
import re
import time

import requests
from src.common.config import APP_CONFIG
from src.common.category_catalog import suggest_item_category
from src.api.kakeibo.receipt.taxPrice import enrich_detail_prices, normalize_tax_rate


log = logging.getLogger(__name__)


def clean_json_text(text: str) -> str:
    """
    AI が ```json ... ``` を付けた場合に外側だけ取り除く。
    
    Args:
    
    Returns:
    """
    if not text:
        return ""

    text = text.strip()

    if text.startswith("```json"):
        text = text.replace("```json", "", 1)
    elif text.startswith("```"):
        text = text.replace("```", "", 1)

    if text.endswith("```"):
        text = text[:-3]

    return text.strip()


def extract_balanced_json_text(text: str) -> str:
    """Return the first balanced JSON object/array found in AI text."""
    raw = str(text or "").strip()
    if not raw:
        return ""

    start = -1
    opening = ""
    for idx, char in enumerate(raw):
        if char in "{[":
            start = idx
            opening = char
            break
    if start < 0:
        return raw

    closing = "}" if opening == "{" else "]"
    stack = []
    in_string = False
    escaped = False
    quote_char = ""

    for idx in range(start, len(raw)):
        char = raw[idx]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote_char:
                in_string = False
            continue

        if char in ("'", '"'):
            in_string = True
            quote_char = char
            continue
        if char in "{[":
            stack.append(char)
            continue
        if char in "}]":
            if not stack:
                continue
            expected = "}" if stack[-1] == "{" else "]"
            if char != expected:
                continue
            stack.pop()
            if not stack:
                return raw[start:idx + 1]

    if raw[start:].endswith(closing):
        return raw[start:]
    return raw


def repair_json_text(text: str) -> str:
    """Fix common AI JSON slips without changing valid JSON."""
    repaired = extract_balanced_json_text(clean_json_text(text))
    repaired = re.sub(r",(\s*[}\]])", r"\1", repaired)
    repaired = re.sub(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:", r'\1"\2":', repaired)
    return repaired.strip()


def loads_ai_json(text: str):
    """Parse JSON returned by AI with a small repair pass for common formatting slips."""
    raw_text = clean_json_text(text)
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        repaired = repair_json_text(raw_text)
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            value = ast.literal_eval(repaired)
            return json.loads(json.dumps(value, ensure_ascii=False))


def to_int(value):
    """カンマ付き文字列や None を安全に整数へ変換する。"""
    if value is None:
        return 0
    if isinstance(value, int):
        return value

    try:
        number = float(str(value).replace(",", "").strip())
        return int(number) if number == int(number) else round(number, 2)
    except Exception:
        return 0


def optional_int(value):
    """AIが返さなかった価格と、0円の価格を区別して整数へ変換する。"""
    if value in (None, ""):
        return None
    return to_int(value)


def normalize_date(value: str) -> str:
    """日付を画面入力で使う YYYY-MM-DD 形式へ寄せる。"""
    raw = str(value or "").strip()
    if not raw:
        return ""

    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", raw):
        y, m, d = raw.split("-")
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"

    digits = re.sub(r"\D", "", raw)
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"

    return raw


def normalize_time(value: str) -> str:
    """時刻を画面入力で使う HH:MM 形式へ寄せる。"""
    raw = str(value or "").strip()
    if not raw:
        return ""

    if re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", raw):
        parts = raw.split(":")
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"

    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 4:
        return f"{digits[:2]}:{digits[2:4]}"

    return raw


def normalize_invoice_number(value: str) -> str:
    """登録番号は T + 13桁だけを有効扱いにする。"""
    digits = re.sub(r"\D", "", str(value or "").replace("T", "").replace("t", ""))
    return f"T{digits}" if len(digits) == 13 else ""


def clean_category_label(value) -> str:
    """AI が返しがちな「■ 食費」のような装飾を外す。"""
    return str(value or "").replace("■", "").strip()


def get_category_name(item: dict, key: str) -> str:
    """DB 由来の大文字キーを安全に読む。"""
    if not isinstance(item, dict):
        return ""
    aliases = {
        "CATEGORY1_NAME": ("CATEGORY1_NAME", "category1Name", "category1_name", "category1"),
        "CATEGORY2_NAME": ("CATEGORY2_NAME", "category2Name", "category2_name", "category2"),
    }
    for alias in aliases.get(key.upper(), (key, key.upper())):
        value = item.get(alias)
        if value not in (None, ""):
            return clean_category_label(value)
    return ""


def get_category_tax_rate(item: dict):
    """DB形式と画面のcamelCase形式の両方から税率を読む。"""
    if not isinstance(item, dict):
        return None
    for key in ("TAX_RATE", "taxRate", "tax_rate"):
        if item.get(key) not in (None, ""):
            return item.get(key)
    return None


def build_category_prompt(categories: dict) -> str:
    """
    ソフトから渡された分類マスタを AI に見せる文字列へ変換する。
    現在の家計簿は category1 / category2 の2階層。
    """
    if not isinstance(categories, dict):
        categories = {}

    category1_list = categories.get("category1") or []
    category2_list = categories.get("category2") or []

    category1_names = [
        get_category_name(item, "CATEGORY1_NAME")
        for item in category1_list
    ]
    category1_names = [name for name in category1_names if name]

    grouped = {}
    for item in category2_list:
        parent = get_category_name(item, "CATEGORY1_NAME")
        child = get_category_name(item, "CATEGORY2_NAME")
        tax_rate = get_category_tax_rate(item)

        if not parent or not child:
            continue

        grouped.setdefault(parent, []).append((child, tax_rate))

    lines = []

    for parent in category1_names:
        lines.append(f"■ {parent}")
        children = grouped.get(parent, [])

        if not children:
            lines.append("- 未分類")

        for child, tax_rate in children:
            suffix = f" / taxRate={tax_rate}" if tax_rate not in (None, "") else ""
            lines.append(f"- {child}{suffix}")

    for parent, children in grouped.items():
        if parent in category1_names:
            continue

        lines.append(f"■ {parent}")
        for child, tax_rate in children:
            suffix = f" / taxRate={tax_rate}" if tax_rate not in (None, "") else ""
            lines.append(f"- {child}{suffix}")

    return "\n".join(lines) if lines else "■ その他\n- 未分類"


def category_pairs(categories: dict) -> set[tuple[str, str]]:
    """後処理で AI の分類が存在するか確認するための集合を作る。"""
    if not isinstance(categories, dict):
        return set()

    pairs = set()
    for item in categories.get("category2") or []:
        parent = get_category_name(item, "CATEGORY1_NAME")
        child = get_category_name(item, "CATEGORY2_NAME")
        if parent and child:
            pairs.add((parent, child))
    return pairs


def category_tax_rate_map(categories: dict) -> dict[tuple[str, str], float]:
    """分類ペアごとの税率を後処理で参照できるようにする。"""
    if not isinstance(categories, dict):
        return {}

    result = {}
    for item in categories.get("category2") or []:
        parent = get_category_name(item, "CATEGORY1_NAME")
        child = get_category_name(item, "CATEGORY2_NAME")
        if not parent or not child:
            continue
        result[(parent, child)] = get_category_tax_rate(item)
    return result


def fallback_category(item_name: str, pairs: set[tuple[str, str]]) -> tuple[str, str]:
    """
    AI が分類できなかった場合の最低限の補正。
    登録・移行と共通の高確度ルールだけを使用する。
    """
    # 2026-11-06 Codex: 登録・移行と同じ共通辞書を使用し、AI後処理だけ旧分類へ戻る不整合を防ぐ。
    suggestion = suggest_item_category(item_name)
    if suggestion and suggestion[:2] in pairs:
        return suggestion[:2]

    # 2026-11-05 Codex: 推測できない商品は任意の分類へ寄せず、利用者が後から確認できる未分類へ集約する。
    if ("その他", "未分類") in pairs:
        return ("その他", "未分類")
    return next(iter(sorted(pairs)), ("その他", "未分類"))


RESTAURANT_KEYWORDS = (
    "ラーメン", "食堂", "レストラン", "カフェ", "喫茶", "居酒屋", "焼肉", "寿司",
    "松屋", "すき家", "吉野家", "日高屋", "ガスト", "サイゼリヤ",
    "マクドナルド", "ケンタッキー", "王将",
)
SUPERMARKET_KEYWORDS = (
    "ベルク", "ライフ", "イオン", "イトーヨーカドー", "ロピア", "業務スーパー",
    "オーケー", "西友", "マルエツ", "ヤオコー",
)
RESTAURANT_ITEM_KEYWORDS = (
    "ラーメン", "餃子", "チャーハン", "定食", "セット", "大盛", "替玉",
    "生ビール", "ドリンクバー",
)


def is_restaurant_receipt(supplier_name: str, items: list[dict]) -> bool:
    """店舗名と明細構成から、飲食店での外食レシートか判定する。"""
    supplier_text = str(supplier_name or "")
    if any(keyword in supplier_text for keyword in SUPERMARKET_KEYWORDS):
        return False
    if any(keyword in supplier_text for keyword in RESTAURANT_KEYWORDS):
        return True

    item_text = " ".join(str(item.get("itemName") or "") for item in items)
    score = sum(1 for keyword in RESTAURANT_ITEM_KEYWORDS if keyword in item_text)
    return score >= 2


def apply_contextual_category(receipt: dict, pairs: set[tuple[str, str]]) -> dict:
    """飲食店のレシートでは商品名より利用場面を優先して外食へ分類する。"""
    restaurant_pair = ("食費", "外食")
    details = receipt.get("receiptDetails") or []
    if restaurant_pair not in pairs:
        return receipt
    if not is_restaurant_receipt(receipt.get("supplierName"), details):
        return receipt

    for item in details:
        item["category1"], item["category2"] = restaurant_pair
    return receipt


NON_ITEM_NAME_PATTERN = re.compile(
    r"^(?:"
    r"小計|合計|総合計|お買上(?:金額|額)?|請求額|支払(?:額|金額)?|"
    r"現金|クレジット|カード|電子マネー|預り|お預り|釣銭|おつり|"
    r"消費税(?:等|額)?|内消費税|外税|内税|税額|"
    r"(?:8|10)(?:\.0)?%対象(?:額)?|軽減税率対象(?:額)?|"
    r"ガソリン税|揮発油税|地方揮発油税|"
    r"ポイント(?:利用|付与|残高)?"
    r")$",
    re.IGNORECASE,
)


def is_non_item_detail(item_name: str) -> bool:
    """税額、合計、支払情報などの商品ではない明細を除外する。"""
    normalized = re.sub(r"[\s:：()（）【】\[\]＊*※]+", "", str(item_name or ""))
    normalized = re.sub(r"[¥￥]?\d[\d,]*(?:円)?$", "", normalized)
    return not normalized or bool(NON_ITEM_NAME_PATTERN.fullmatch(normalized))


def build_receipt_prompt(categories: dict) -> str:
    """レシート解析用の最終プロンプトを作る。"""
    category_text = build_category_prompt(categories)

    return f"""レシート画像を読み取り、家計簿登録用の JSON だけを返してください。
説明文、Markdown、コードブロックは禁止です。

レシートではない画像の場合は no@#@#@# だけを返してください。
画像が暗い、ブレている、文字が小さい、金額や商品名が読めないなど、登録に必要な内容を十分に識別できない場合は AI_RECEIPT_UNREADABLE だけを返してください。

分類は必ず下の分類一覧から選んでください。自由入力は禁止です。
receiptDetails の各明細は category1/category2/taxRate を必ず入れてください。空文字は禁止です。
category1 には「■」の分類名、category2 にはその下の項目名を入れてください。
商品名・店舗・利用場面から合理的に判断できない場合は「その他 > 未分類」を選んでください。
- 分類は商品名だけでなく、店舗名・業態・レシート全体の利用場面を優先してください。
- 飲食店、レストラン、ラーメン店、カフェ、ファストフード、居酒屋では、食品名でも「食費 > 外食」を優先してください。
- スーパー、ドラッグストア、コンビニで購入した食品は、商品名に応じた食品分類を選んでください。
- 同じラーメンでも、飲食店で食べた場合は外食、スーパーで購入した袋麺・カップ麺は麺類などに分類してください。

【分類一覧】
{category_text}

【読み取りルール】
- あなたの担当は印字内容の読み取り、商品行の識別、分類候補の選択です。税計算の推測を優先しないでください。
- 商品名、数量、印字単価、値引き、印字行金額をレシートに書かれた通りに読み取ってください。
- 読めない数字を周辺の合計から無理に逆算しないでください。主要項目が読めない場合は AI_RECEIPT_UNREADABLE を返してください。
- 店舗名（○○ ××店）(例：ローソン 秦野平沢店)、日付、時刻、登録番号が読める場合は入れてください。
- 店舗名、日付、合計金額、明細の大部分が読めない場合は推測せず AI_RECEIPT_UNREADABLE を返してください。
- 画像が横向き・逆向きでも、文字の向きを補正して読んでください。
- 日付は YYYY-MM-DD、時刻は HH:MM にしてください。
- invoiceRegistrationNumber は T + 13桁で読めた場合だけ入れてください。読めない場合は空文字。
- 日本のスーパーのように商品行が税抜で、下部に「8.0%対象」「10.0%対象」「消費税等」「合計」がある場合、taxFlag は "0" にしてください。
- 商品行が税込価格として印字されている場合又は「小計」と「合計」金額が違うの時 taxFlag は "1" にしてください。判断できない場合は "0"。
- receiptInfo.totalPrice は必ずレシート下部の「合計」「お買上額」「ご請求額」に相当する最終支払前の合計金額を入れてください。「小計」「税額」「お預り」「おつり」「ポイント」は入れないでください。
- quantity が読めない場合は 1。
- quantity を 2 以上にしてよいのは、商品行または直後の行に「×2」「2点」「数量 2」「2個」のような購入数量の明記がある場合だけです。商品コード、税率、容量、規格、行番号を数量にしないでください。
- quantity を 2 以上にした場合は quantityEvidence に根拠となった印字文字列をそのまま入れてください。根拠がない場合は quantity=1、quantityEvidence="" にしてください。
- 商品行に「¥」または「￥」がある場合、通貨記号の直後に印字された最初の金額をその商品の価格として読み取ってください。通貨記号より左側の数字を価格にしないでください。
- priceEvidence には価格判断に使った「¥1,280」「￥ 198」のような通貨記号を含む印字文字列をそのまま入れてください。通貨記号がないレシートでは価格欄の印字を入れてください。
- discount がない場合は 0。値引きがある場合、discount は必ず正の整数で入れてください。マイナス値は禁止です。
- 商品の直下や近くに「値引」「割引」「50%」「40%」「30%」などの行がある場合は、別明細に分けず、直前の商品明細の discount に入れてください。
- unitPrice は taxFlag に対応する値引き前の商品単価、totalPrice は値引き後の税込明細金額を入れてください。
- 各明細は税抜・税込の両方を返してください。taxExcludedUnitPrice / taxExcludedTotalPrice は税抜、taxIncludedUnitPrice / taxIncludedTotalPrice は税込です。
- レシートに片方しか印字されていない場合は、taxRate を使ってもう片方を計算してください。金額は1円単位で四捨五入してください。
- taxFlag が "0" の場合は unitPrice に税抜単価、taxFlag が "1" の場合は unitPrice に税込単価を入れてください。totalPrice は税込明細金額を入れてください。
- taxExcludedTotalPrice は税抜単価 × 数量 - 税抜値引額、taxIncludedTotalPrice は税込単価 × 数量 - 税込値引額を基本にしてください。
- レジ袋は商品明細として残し、日用品に分類してください。
- 商品名はレシート上の省略語、カナ、英数字を補完し、何を買ったか分かる自然な名前にしてください。
- ブランド名、容量、味、種類、部位、個数などが読める場合は itemName に含めてください。読めない内容は推測しすぎないでください。
- ポイント付与、ポイント利用、ポイント残高、会員番号、支払方法、預り金、おつり、税率別対象額、消費税額は receiptDetails に入れないでください。
- 8%対象/10%対象の税額行そのものは receiptDetails に入れないでください。税率は分類の taxRate から後続システムが計算します。
- 小計、合計、内税、外税、消費税、ガソリン税、支払額、現金、カードの行は絶対に商品明細にしないでください。
- taxRate は選択した category1/category2 の分類一覧に記載された値をそのまま返してください。独自判断で変更しないでください。
- taxExcludedUnitPrice、taxExcludedTotalPrice、taxIncludedUnitPrice、taxIncludedTotalPrice は後続システムで再計算されます。印字から確定できない値は 0 にしてください。
- 読み取った明細 totalPrice の合計に税を加えた金額が receiptInfo.totalPrice と大きく合わない場合、明細の読み落としや値引きの紐付けを見直してください。

【出力形式】
{{
  "receiptInfo": {{
    "invoiceRegistrationNumber": "",
    "supplierName": "",
    "receiptDate": "",
    "receiptTime": "",
    "taxFlag": "0",
    "totalPrice": 0,
    "receiptDetails": [
      {{
        "itemName": "",
        "category1": "",
        "category2": "",
        "taxRate": 0.1,
        "quantity": 1,
        "quantityEvidence": "",
        "unitPrice": 0,
        "priceEvidence": "",
        "discount": 0,
        "totalPrice": 0,
        "taxExcludedUnitPrice": 0,
        "taxExcludedTotalPrice": 0,
        "taxIncludedUnitPrice": 0,
        "taxIncludedTotalPrice": 0
      }}
    ]
  }}
}}
"""


def build_receipt_category_mapping_prompt(categories: dict) -> str:
    """抽出済みレシート明細を家計簿カテゴリへ寄せるプロンプトを作る。"""
    category_text = build_category_prompt(categories)

    return f"""抽出済みレシートJSONを、家計簿登録用のカテゴリへ分類し直してください。
説明文、Markdown、コードブロックは禁止です。JSONだけを返してください。

分類は必ず下の分類一覧から選んでください。自由入力は禁止です。
receiptDetails の各明細は category1/category2/taxRate を必ず入れてください。空文字は禁止です。
category1 には「■」の分類名、category2 にはその下の項目名を入れてください。
商品名・店舗・利用場面から合理的に判断できない場合は「その他 > 未分類」を選んでください。
- 分類は商品名だけでなく、店舗名・業態・レシート全体の利用場面を優先してください。
- 飲食店のレシートは食品名でも「食費 > 外食」、スーパー等で購入した食品は商品別分類を優先してください。

【分類一覧】
{category_text}

【変換ルール】
- 入力JSONの receiptInfo 構造を保ったまま返してください。
- 商品名、数量、単価、値引、明細金額、合計金額、日付、時刻、店舗名、登録番号は変更しないでください。
- taxExcludedUnitPrice / taxExcludedTotalPrice / taxIncludedUnitPrice / taxIncludedTotalPrice も変更しないでください。
- 変更してよい項目は receiptDetails の category1/category2/taxRate だけです。
- 入力明細に belcCategoryCode / belcCategoryName がある場合、それはベルク側の商品分類です。分類判断の参考にしてください。
- belcCategoryCode / belcCategoryName を category1/category2 にそのまま入れることは禁止です。最終分類は必ず分類一覧から選んでください。
- taxRate は分類一覧に taxRate がある場合はそれを優先してください。
- 入力に軽減税率由来の taxRate=0.08 がある食品は、分類一覧と矛盾しない範囲で 0.08 を維持してください。
- レジ袋や日用品は食品分類に入れないでください。
- ポイント、支払方法、税額行、合計行が明細に混ざっている場合は receiptDetails から除外してください。
- receiptDetailCount は返却する receiptDetails の件数に合わせてください。

【出力形式】
{{
  "receiptInfo": {{
    "invoiceRegistrationNumber": "",
    "supplierName": "",
    "receiptDate": "",
    "receiptTime": "",
    "taxFlag": "0",
    "totalPrice": 0,
    "receiptDetails": [
      {{
        "itemName": "",
        "category1": "",
        "category2": "",
        "taxRate": 0.1,
        "quantity": 1,
        "unitPrice": 0,
        "discount": 0,
        "totalPrice": 0,
        "taxExcludedUnitPrice": 0,
        "taxExcludedTotalPrice": 0,
        "taxIncludedUnitPrice": 0,
        "taxIncludedTotalPrice": 0
      }}
    ]
  }}
}}
"""


def build_category_pair_mapping_prompt(categories: dict) -> str:
    """外部サービス側カテゴリを家計簿カテゴリへ対応付けるプロンプトを作る。"""
    category_text = build_category_prompt(categories)

    return f"""外部サービス側の商品カテゴリを、家計簿カテゴリへ対応付けてください。
説明文、Markdown、コードブロックは禁止です。JSONだけを返してください。

家計簿カテゴリは必ず下の分類一覧から選んでください。自由入力は禁止です。
category1 には「■」の分類名、category2 にはその下の項目名を入れてください。

【家計簿分類一覧】
{category_text}

【対応付けルール】
- 入力の belcCategoryCode / belcCategoryName はベルク側の商品分類です。
- ベルク側分類をそのまま category1/category2 に入れることは禁止です。
- それぞれのベルク側分類に最も近い家計簿分類を1つだけ選んでください。
- taxRate は選んだ家計簿分類の taxRate を優先してください。
- 判断に迷う場合も、分類一覧の中から最も近いものを選んでください。

【出力形式】
{{
  "mappings": [
    {{
      "belcCategoryCode": "",
      "belcCategoryName": "",
      "category1": "",
      "category2": "",
      "taxRate": 0.1
    }}
  ]
}}
"""


class GeminiReceiptAnalyzer:
    """Gemini REST API を使ってレシート画像またはレシート本文を解析する。"""

    api_retry_count = 5
    api_retry_delay_seconds = 1

    def __init__(self, api_key: str | None = None, model: str | None = None, timeout: int = 40):
        """
        クラスを初期化する。

        Args:
            api_key (str | None): api_keyの値。
            model (str | None): modelの値。
            timeout (int): timeoutの値。

        Returns:
            None: 戻り値なし。
        """
        ai_receipt_config = APP_CONFIG.get("ai_receipt", {})
        self.api_key = (
            api_key
            or os.environ.get("GEMINI_API_KEY")
            or ai_receipt_config.get("gemini_api_key")
            or ai_receipt_config.get("api_key")
            or ""
        )
        self.model = (
            model
            or os.environ.get("GEMINI_MODEL")
            or ai_receipt_config.get("gemini_model")
            or "gemini-2.5-flash-lite"
        )
        self.timeout = timeout

    def normalize_usage(self, usage: dict) -> dict:
        """
        Gemini の usageMetadata を画面・DB保存用の名前へ変換する。

        Args:
            usage (dict): usageの値。

        Returns:
            dict: 処理結果。
        """
        usage = usage or {}
        prompt_tokens = to_int(usage.get("promptTokenCount") or usage.get("prompt_token_count"))
        output_tokens = to_int(usage.get("candidatesTokenCount") or usage.get("candidates_token_count"))
        total_tokens = to_int(usage.get("totalTokenCount") or usage.get("total_token_count"))
        cached_tokens = to_int(usage.get("cachedContentTokenCount") or usage.get("cached_content_token_count"))
        thoughts_tokens = to_int(usage.get("thoughtsTokenCount") or usage.get("thoughts_token_count"))

        if not total_tokens:
            total_tokens = prompt_tokens + output_tokens + thoughts_tokens

        return {
            "model": self.model,
            "promptTokens": prompt_tokens,
            "outputTokens": output_tokens,
            "totalTokens": total_tokens,
            "cachedTokens": cached_tokens,
            "thoughtsTokens": thoughts_tokens,
        }

    def generate_content(self, parts: list[dict], generation_config=None) -> tuple[str, dict]:
        """
        Gemini REST API に parts を渡す。

        Args:
            parts (list[dict]): partsの値。

        Returns:
            tuple[str, dict]: 処理結果。
        """
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY が設定されていません。")

        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent?key={self.api_key}"
        )
        payload = {"contents": [{"parts": parts}]}
        if generation_config:
            payload["generationConfig"] = generation_config

        response = self.post_with_retry(url, payload)
        data = response.json()

        usage = self.normalize_usage(data.get("usageMetadata") or data.get("usage_metadata"))
        log.info(
            "Gemini token usage: prompt=%s, output=%s, total=%s, cached=%s, thoughts=%s",
            usage["promptTokens"],
            usage["outputTokens"],
            usage["totalTokens"],
            usage["cachedTokens"],
            usage["thoughtsTokens"],
        )

        candidates = data.get("candidates", [])
        if not candidates:
            raise ValueError("Gemini から candidates が返っていません。")

        content_parts = candidates[0].get("content", {}).get("parts", [])
        if not content_parts or not content_parts[0].get("text"):
            raise ValueError("Gemini の返答に text がありません。")

        return content_parts[0]["text"], usage

    def post_with_retry(self, url: str, payload: dict):
        """
        Gemini API retry: 5 attempts, 1 second wait for any HTTP/API connection error.

        Args:
            url (str): urlの値。
            payload (dict): payloadの値。

        Returns:
            Any: 処理結果。
        """
        last_error = None
        retryable_status_codes = {408, 429, 500, 502, 503, 504}
        for attempt in range(1, self.api_retry_count + 1):
            try:
                response = requests.post(url, json=payload, timeout=self.timeout)
                if response.ok:
                    return response
                error = RuntimeError(self.gemini_http_error_message(response))
                if response.status_code not in retryable_status_codes:
                    raise error
                last_error = error
            except requests.RequestException as exc:
                last_error = exc
            if attempt >= self.api_retry_count:
                raise last_error
            log.warning(
                "Gemini API call failed (%s/%s); retrying in %s second.",
                attempt,
                self.api_retry_count,
                self.api_retry_delay_seconds,
            )
            time.sleep(self.api_retry_delay_seconds)
        raise last_error

    @staticmethod
    def gemini_http_error_message(response) -> str:
        """
        GeminiのHTTPエラーから秘密情報を含まないメッセージを作る。

        Args:
            response (Any): requestsのレスポンス。

        Returns:
            str: HTTPステータスとGeminiのエラー本文。
        """
        message = "Gemini APIがリクエストを処理できませんでした。"
        try:
            error = (response.json() or {}).get("error") or {}
            message = str(error.get("message") or message).strip()
        except (TypeError, ValueError):
            pass
        return f"Gemini API error ({response.status_code}): {message}"

    def should_retry_api_error(self, exc: Exception) -> bool:
        """
        should_retry_api_errorの処理を実行する。

        Args:
            exc (Exception): excの値。

        Returns:
            bool: 処理結果。
        """
        return isinstance(exc, requests.RequestException)

    def call_gemini_with_image_bytes(self, image_bytes: bytes, mime_type: str, prompt: str) -> tuple[str, dict]:
        """
        画像バイナリとプロンプトを Gemini REST API に渡す。

        Args:
            image_bytes (bytes): image_bytesの値。
            mime_type (str): mime_typeの値。
            prompt (str): promptの値。

        Returns:
            tuple[str, dict]: 処理結果。
        """
        encoded_image = base64.b64encode(image_bytes).decode("utf-8")
        return self.generate_content([
            {"text": prompt},
            {
                "inline_data": {
                    "mime_type": mime_type or "image/jpeg",
                    "data": encoded_image,
                }
            },
        ])

    def call_gemini_with_receipt_text(self, receipt_text: str, prompt: str) -> tuple[str, dict]:
        """
        OCR済みのレシート本文とプロンプトを Gemini REST API に渡す。

        Args:
            receipt_text (str): receipt_textの値。
            prompt (str): promptの値。

        Returns:
            tuple[str, dict]: 処理結果。
        """
        return self.call_gemini_with_text(receipt_text, prompt, label="レシート本文")

    def call_gemini_with_text(self, text: str, prompt: str, label: str = "入力データ") -> tuple[str, dict]:
        """
        任意のテキストとプロンプトを Gemini REST API に渡す共通入口。

        Args:
            text (str): textの値。
            prompt (str): promptの値。
            label (str): labelの値。

        Returns:
            tuple[str, dict]: 処理結果。
        """
        text_prompt = (
            f"{prompt}\n\n"
            f"【{label}】\n"
            f"{text}\n"
        )
        return self.generate_content([{"text": text_prompt}])

    def normalize_ai_receipt(self, data: dict, categories: dict | None = None) -> dict:
        """
        AI が少し違うキー名で返した場合でも、家計簿側の receiptInfo 形式へ寄せる。

        Args:
            data (dict): dataの値。
            categories (dict | None): categoriesの値。

        Returns:
            dict: 処理結果。
        """
        if not isinstance(data, dict):
            raise ValueError("AI JSON がオブジェクトではありません。")

        receipt = data.get("receiptInfo") or data.get("receipt") or data
        raw_items = receipt.get("receiptDetails") or receipt.get("items") or data.get("items") or []
        details = []
        valid_pairs = category_pairs(categories or {})
        tax_rates = category_tax_rate_map(categories or {})
        # 2026-07-03 Codex: Do not trust AI taxFlag; keep printed item prices raw until frontend DB/user selection.
        tax_flag = "1"

        for item in raw_items if isinstance(raw_items, list) else []:
            if not isinstance(item, dict):
                continue

            item_name = str(item.get("itemName") or item.get("name") or "不明商品").strip()
            if is_non_item_detail(item_name):
                log.info("Ignored non-item receipt detail.")
                continue

            total_price = to_int(
                item.get("totalPrice")
                if item.get("totalPrice") is not None
                else item.get("price")
                if item.get("price") is not None
                else item.get("amount")
            )
            quantity = to_int(item.get("quantity")) or 1
            quantity_evidence = str(item.get("quantityEvidence") or item.get("quantity_evidence") or "").strip()
            raw_unit_price = optional_int(item.get("unitPrice") or item.get("unit_price"))
            # 2026-11-11 Codex: 数量根拠がない複数判定は、税率・商品コード・容量の誤読として1件へ戻す。
            if quantity > 1 and not quantity_evidence:
                quantity = 1
                raw_unit_price = total_price
            # 2026-07-03 Codex: If AI only returns a line total, derive unit price from quantity.
            unit_price = raw_unit_price if raw_unit_price is not None else (total_price / quantity if quantity else total_price)

            category1 = clean_category_label(item.get("category1") or item.get("category_1") or "")
            category2 = clean_category_label(item.get("category2") or item.get("category_2") or item.get("category_3") or "")
            if valid_pairs and (category1, category2) not in valid_pairs:
                category1, category2 = fallback_category(item_name, valid_pairs)
            if valid_pairs and (category1, category2) not in valid_pairs:
                # 2026-11-05 Codex: マスタ不整合時も辞書順で固定し、実行ごとに分類が変わることを防ぐ。
                category1, category2 = next(iter(sorted(valid_pairs)))

            master_tax_rate = tax_rates.get((category1, category2))
            ai_tax_rate = (
                item.get("taxRate")
                if item.get("taxRate") is not None
                else item.get("tax_rate")
            )
            tax_rate = normalize_tax_rate(
                master_tax_rate if master_tax_rate not in (None, "") else ai_tax_rate,
                0.1,
            )

            normalized_detail = {
                "itemName": item_name,
                "category1": category1,
                "category2": category2,
                "taxRate": tax_rate,
                "quantity": quantity,
                "unitPrice": unit_price,
                "discount": to_int(item.get("discount")),
                "totalPrice": total_price,
                "taxExcludedUnitPrice": optional_int(item.get("taxExcludedUnitPrice")),
                "taxExcludedTotalPrice": optional_int(item.get("taxExcludedTotalPrice")),
                "taxIncludedUnitPrice": optional_int(item.get("taxIncludedUnitPrice")),
                "taxIncludedTotalPrice": optional_int(item.get("taxIncludedTotalPrice")),
            }
            prices = enrich_detail_prices(normalized_detail, tax_flag)
            normalized_detail.update(prices)
            # フォームの単価は税区分に合わせ、明細合計は常に税込で表示する。
            normalized_detail["unitPrice"] = (
                prices["taxExcludedUnitPrice"]
                if tax_flag == "0"
                else prices["taxIncludedUnitPrice"]
            )
            normalized_detail["totalPrice"] = prices["taxIncludedTotalPrice"]
            details.append(normalized_detail)

        total_price = to_int(
            receipt.get("totalPrice")
            if receipt.get("totalPrice") is not None
            else receipt.get("total")
        )
        if not total_price:
            total_price = sum(item["totalPrice"] for item in details)
        detail_total = sum(item["totalPrice"] for item in details)
        if total_price and details and detail_total != total_price:
            log.warning(
                "Receipt total mismatch after normalization: receipt=%s, details=%s, difference=%s",
                total_price,
                detail_total,
                total_price - detail_total,
            )

        normalized_receipt = {
                "invoiceRegistrationNumber": normalize_invoice_number(
                    receipt.get("invoiceRegistrationNumber")
                    or receipt.get("invoiceNo")
                    or receipt.get("invoiceNumber")
                ),
                "supplierName": str(
                    receipt.get("supplierName")
                    or receipt.get("store")
                    or receipt.get("storeName")
                    or receipt.get("shopName")
                    or ""
                ).strip(),
                "receiptDate": normalize_date(receipt.get("receiptDate") or receipt.get("date")),
                "receiptTime": normalize_time(receipt.get("receiptTime") or receipt.get("time")),
                "taxFlag": tax_flag,
                "pricesAreRaw": True,
                "needsTaxSelection": True,
                "totalPrice": total_price,
                "receiptDetailCount": len(details),
                "receiptDetails": details,
        }
        apply_contextual_category(normalized_receipt, valid_pairs)
        for detail in normalized_receipt["receiptDetails"]:
            master_tax_rate = tax_rates.get((detail["category1"], detail["category2"]))
            if master_tax_rate not in (None, ""):
                detail["taxRate"] = normalize_tax_rate(master_tax_rate, detail["taxRate"])

        return {"receiptInfo": normalized_receipt}

    def attach_usage(self, response: dict, usage: dict | None) -> dict:
        """
        レスポンス直下と body の両方に token 使用量を入れて、後続処理で取りやすくする。

        Args:
            response (dict): responseの値。
            usage (dict | None): usageの値。

        Returns:
            dict: 処理結果。
        """
        response["usage"] = usage or self.normalize_usage({})

        body = response.get("body")
        if isinstance(body, dict):
            body["usage"] = response["usage"]

        return response

    def parse_gemini_receipt_text(self, ai_text: str, usage=None, categories=None) -> dict:
        """
        AI の生テキストを家計簿が使える API レスポンスへ変換する。

        Args:
            ai_text (str): ai_textの値。
            usage (Any): usageの値。
            categories (Any): categoriesの値。

        Returns:
            dict: 処理結果。
        """
        raw_text = clean_json_text(ai_text)
        log.info("Gemini receipt response length=%s", len(raw_text))

        if raw_text.strip().lower() == "no@#@#@#":
            return self.attach_usage({
                "statusCode": 204,
                "body": {
                    "code": "NOT_RECEIPT",
                    "errorMessage": "この画像はレシートではありません。",
                },
            }, usage)

        if raw_text.strip().upper() == "AI_RECEIPT_UNREADABLE":
            return self.attach_usage({
                "statusCode": 422,
                "body": {
                    "code": "AI_RECEIPT_UNREADABLE",
                    "errorMessage": "画像が不鮮明なため、レシート内容を十分に識別できませんでした。撮り直してください。",
                },
            }, usage)

        return self.attach_usage({
            "statusCode": 200,
            "body": self.normalize_ai_receipt(loads_ai_json(raw_text), categories),
        }, usage)

    def analyze_text_with_prompt(self, text: str, prompt: str, categories=None, label: str = "入力データ") -> dict:
        """
        用途別プロンプトでテキストを解析し、receiptInfo形式へ正規化する。

        Args:
            text (str): textの値。
            prompt (str): promptの値。
            categories (Any): categoriesの値。
            label (str): labelの値。

        Returns:
            dict: 処理結果。
        """
        try:
            if not str(text or "").strip():
                return {
                    "statusCode": 400,
                    "body": {"errorMessage": "解析対象テキストを入力してください。"},
                }
            ai_text, usage = self.call_gemini_with_text(str(text), prompt, label=label)
            return self.parse_gemini_receipt_text(ai_text, usage, categories)
        except Exception as e:
            log.exception("Receipt AI text analyze failed.")
            return {
                "statusCode": 400,
                "body": {"errorMessage": str(e)},
            }

    def analyze_json_with_prompt(self, text: str, prompt: str, label: str = "入力データ") -> dict:
        """
        用途別プロンプトでJSON応答を受け取る共通入口。

        Args:
            text (str): textの値。
            prompt (str): promptの値。
            label (str): labelの値。

        Returns:
            dict: 処理結果。
        """
        try:
            if not str(text or "").strip():
                return {
                    "statusCode": 400,
                    "body": {"errorMessage": "解析対象テキストを入力してください。"},
                }
            ai_text, usage = self.call_gemini_with_text(str(text), prompt, label=label)
            raw_text = clean_json_text(ai_text)
            log.info("Gemini raw json text cleaned: %s", raw_text[:1000])
            return self.attach_usage({
                "statusCode": 200,
                "body": loads_ai_json(raw_text),
            }, usage)
        except Exception as e:
            log.exception("Receipt AI json analyze failed.")
            return {
                "statusCode": 400,
                "body": {"errorMessage": str(e)},
            }

    def analyze_payload(self, request: dict) -> dict:
        """
        HTTP でも Lambda 直接呼び出しでも使う、実際の解析処理。

        Args:
            request (dict): requestの値。

        Returns:
            dict: 処理結果。
        """
        try:
            image_base64 = str((request or {}).get("imageBase64") or "")
            mime_type = str((request or {}).get("imageMimeType") or "image/jpeg")
            receipt_text = str((request or {}).get("receiptText") or (request or {}).get("text") or "").strip()
            categories = (request or {}).get("categories") or {}

            if image_base64.startswith("data:") and "," in image_base64:
                image_base64 = image_base64.split(",", 1)[1]

            if not image_base64 and not receipt_text:
                return {
                    "statusCode": 400,
                    "body": {"errorMessage": "画像またはレシート本文を入力してください。"},
                }

            prompt = (request or {}).get("prompt") or build_receipt_prompt(categories)
            if image_base64:
                image_bytes = base64.b64decode(image_base64)
                log.info(
                    "Receipt image received: size=%s bytes, mime=%s",
                    len(image_bytes),
                    mime_type,
                )
                ai_text, usage = self.call_gemini_with_image_bytes(image_bytes, mime_type, prompt)
            else:
                log.info("Receipt text received: length=%s chars", len(receipt_text))
                ai_text, usage = self.call_gemini_with_receipt_text(receipt_text, prompt)

            return self.parse_gemini_receipt_text(ai_text, usage, categories)

        except Exception as e:
            log.exception("Receipt AI analyze failed.")
            return {
                "statusCode": 400,
                "body": {"errorMessage": str(e)},
            }
