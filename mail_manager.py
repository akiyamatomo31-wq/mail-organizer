import argparse
import csv
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Iterable


SUPPORTED_EXTENSIONS = {".eml", ".txt", ".json", ".csv"}

CATEGORY_RULES = {
    "請求": ["請求", "請求書", "支払い", "入金", "invoice"],
    "注文": ["注文", "発注", "購入", "納品", "order"],
    "会議": ["会議", "打ち合わせ", "ミーティング", "meeting"],
    "採用": ["採用", "面接", "選考", "履歴書", "内定"],
    "案内": ["案内", "お知らせ", "通知", "information"],
}

PURPOSE_RULES = {
    "重要": ["重要", "至急", "緊急", "urgent"],
    "要返信": ["返信", "ご回答", "返事", "reply"],
    "要確認": ["確認", "ご確認", "check"],
    "要対応": ["対応", "手続き", "提出", "期限"],
}


@dataclass
class Mail:
    source: str
    subject: str = ""
    sender: str = ""
    recipients: str = ""
    date: str = ""
    body: str = ""


def clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_date(value: object) -> str:
    text = clean_text(value)
    if not text:
        return ""

    formats = (
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
    )

    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).isoformat(sep=" ")
        except ValueError:
            pass

    return text


def extract_body(message) -> str:
    if not message.is_multipart():
        return message.get_content()

    parts = [
        part.get_content()
        for part in message.walk()
        if part.get_content_type() == "text/plain"
        and not part.get_filename()
    ]
    return "\n".join(parts)


def read_eml(path: Path) -> list[Mail]:
    with path.open("rb") as file:
        message = BytesParser(policy=policy.default).parse(file)

    return [
        Mail(
            source=str(path),
            subject=clean_text(message.get("subject")),
            sender=clean_text(message.get("from")),
            recipients=clean_text(message.get("to")),
            date=normalize_date(message.get("date")),
            body=extract_body(message).strip(),
        )
    ]


def read_txt(path: Path) -> list[Mail]:
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()
    fields: dict[str, str] = {}
    body_start = 0

    pattern = re.compile(
        r"^(subject|件名|from|差出人|to|宛先|date|日付)\s*[:：]\s*(.*)$",
        re.IGNORECASE,
    )

    for i, line in enumerate(lines):
        match = pattern.match(line.strip())

        if not line.strip():
            body_start = i + 1
            break

        if not match:
            body_start = i
            break

        fields[match.group(1).lower()] = match.group(2)
        body_start = i + 1

    return [
        Mail(
            source=str(path),
            subject=clean_text(
                fields.get("subject")
                or fields.get("件名")
                or path.stem
            ),
            sender=clean_text(
                fields.get("from")
                or fields.get("差出人")
            ),
            recipients=clean_text(
                fields.get("to")
                or fields.get("宛先")
            ),
            date=normalize_date(
                fields.get("date")
                or fields.get("日付")
            ),
            body="\n".join(lines[body_start:]).strip(),
        )
    ]


def mail_from_mapping(data: dict[str, object], source: str) -> Mail:
    def get(*keys: str) -> object:
        return next(
            (data[key] for key in keys if data.get(key)),
            "",
        )

    return Mail(
        source=source,
        subject=clean_text(get("subject", "件名", "title")),
        sender=clean_text(get("from", "sender", "差出人")),
        recipients=clean_text(get("to", "recipients", "宛先")),
        date=normalize_date(get("date", "日付")),
        body=str(get("body", "本文", "content")).strip(),
    )


def read_json(path: Path) -> list[Mail]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))

    if isinstance(data, dict):
        data = data.get("emails", data)

    rows = data if isinstance(data, list) else [data]

    return [
        mail_from_mapping(row, str(path))
        for row in rows
        if isinstance(row, dict)
    ]


def read_csv_file(path: Path) -> list[Mail]:
    with path.open("r", encoding="utf-8-sig", newline="") as file:
        return [
            mail_from_mapping(row, str(path))
            for row in csv.DictReader(file)
        ]


READERS = {
    ".eml": read_eml,
    ".txt": read_txt,
    ".json": read_json,
    ".csv": read_csv_file,
}


def load_mails(folder: Path) -> Iterable[Mail]:
    for path in sorted(folder.rglob("*")):
        reader = READERS.get(path.suffix.lower())

        if not path.is_file() or not reader:
            continue

        try:
            yield from reader(path)
        except (OSError, UnicodeError, ValueError) as error:
            print(f"警告: {path}を読み込めませんでした ({error})")


def classify(mail: Mail) -> tuple[str, list[str]]:
    target = f"{mail.subject} {mail.body}".casefold()

    scores = {
        name: sum(
            target.count(word.casefold())
            for word in words
        )
        for name, words in CATEGORY_RULES.items()
    }

    category = (
        max(scores, key=scores.get)
        if any(scores.values())
        else "その他"
    )

    purposes = [
        name
        for name, words in PURPOSE_RULES.items()
        if any(word.casefold() in target for word in words)
    ]

    return category, purposes or ["参考"]


def connect_database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS emails (
            id INTEGER PRIMARY KEY,
            source TEXT,
            subject TEXT,
            sender TEXT,
            recipients TEXT,
            sent_date TEXT,
            body TEXT,
            category TEXT,
            purposes TEXT,
            UNIQUE(source, subject, sender, sent_date, body)
        )
        """
    )
    return connection


def import_folder(folder: Path, database: Path) -> None:
    if not folder.is_dir():
        raise SystemExit(f"フォルダが見つかりません: {folder}")

    with connect_database(database) as connection:
        added = 0

        for mail in load_mails(folder):
            category, purposes = classify(mail)

            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO emails
                (
                    source, subject, sender, recipients,
                    sent_date, body, category, purposes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mail.source,
                    mail.subject,
                    mail.sender,
                    mail.recipients,
                    mail.date,
                    mail.body,
                    category,
                    ",".join(purposes),
                ),
            )
            added += cursor.rowcount

        total = connection.execute(
            "SELECT COUNT(*) FROM emails"
        ).fetchone()[0]

    print(f"{added}件を追加しました。保存済み: {total}件")


def search(
    database: Path,
    query: str = "",
    category: str = "",
    purpose: str = "",
    sender: str = "",
    limit: int = 20,
) -> None:
    filters = {
        "(subject LIKE ? OR body LIKE ?)": (
            [f"%{query}%", f"%{query}%"]
            if query else None
        ),
        "category LIKE ?": (
            [f"%{category}%"]
            if category else None
        ),
        "purposes LIKE ?": (
            [f"%{purpose}%"]
            if purpose else None
        ),
        "sender LIKE ?": (
            [f"%{sender}%"]
            if sender else None
        ),
    }

    conditions = [
        condition
        for condition, values in filters.items()
        if values
    ]

    values = [
        value
        for items in filters.values()
        if items
        for value in items
    ]

    where = (
        f" WHERE {' AND '.join(conditions)}"
        if conditions else ""
    )

    values.append(max(1, limit))

    with connect_database(database) as connection:
        rows = connection.execute(
            f"""
            SELECT *
            FROM emails
            {where}
            ORDER BY sent_date DESC, id DESC
            LIMIT ?
            """,
            values,
        ).fetchall()

    if not rows:
        print("該当するメールはありません。")
        return

    print(f"{len(rows)}件見つかりました。\n")

    for row in rows:
        body = clean_text(row["body"])
        preview = body[:120] + ("…" if len(body) > 120 else "")

        print(f"[{row['id']}] {row['subject'] or '(件名なし)'}")
        print(f"  分類: {row['category']} / 用途: {row['purposes']}")
        print(
            f"  差出人: {row['sender'] or '(不明)'}"
            f" / 日付: {row['sent_date'] or '(不明)'}"
        )
        print(f"  本文: {preview}\n")


def interactive_search(database: Path) -> None:
    print("終了するにはキーワードにqと入力してください。")

    while True:
        query = input("\nキーワード: ").strip()

        if query.casefold() in {"q", "quit", "終了"}:
            break

        search(
            database,
            query,
            input("内容分類: ").strip(),
            input("用途: ").strip(),
            input("差出人: ").strip(),
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="メールを分類してSQLiteへ保存・検索します。"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("emails.db"),
    )

    commands = parser.add_subparsers(
        dest="command",
        required=True,
    )

    importer = commands.add_parser("import")
    importer.add_argument("folder", type=Path)

    finder = commands.add_parser("search")
    finder.add_argument("query", nargs="?", default="")
    finder.add_argument("--category", default="")
    finder.add_argument("--purpose", default="")
    finder.add_argument("--sender", default="")
    finder.add_argument("--limit", type=int, default=20)

    commands.add_parser("easy")
    return parser


def main() -> None:
    args = build_parser().parse_args()

    if args.command == "import":
        import_folder(args.folder, args.db)
    elif args.command == "search":
        search(
            args.db,
            args.query,
            args.category,
            args.purpose,
            args.sender,
            args.limit,
        )
    else:
        interactive_search(args.db)


if __name__ == "__main__":
    main()