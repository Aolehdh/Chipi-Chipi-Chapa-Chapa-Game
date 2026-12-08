import base64
import io
import json
import mimetypes
import re
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup
from flask import Flask, render_template, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 250 * 1024 * 1024  # до 250 МБ на загрузку


def normalize_text(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def truncate_preview(text: str, limit: int = 30) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[:limit].rstrip() + "..."


def extract_json_text(raw_text) -> str:
    if isinstance(raw_text, str):
        return raw_text
    if isinstance(raw_text, list):
        parts = []
        for item in raw_text:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return ""


def parse_timestamp(date_str: str, unixtime=None) -> float | None:
    if unixtime is not None:
        try:
            return float(unixtime)
        except (ValueError, TypeError):
            pass

    if not date_str:
        return None

    cleaned = re.sub(r"\s*GMT[+-]\d{1,2}:?\d{0,2}\s*$", "", date_str.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*UTC[+-]\d{1,2}:?\d{0,2}\s*$", "", cleaned, flags=re.IGNORECASE)

    formats = [
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d.%m.%Y %H:%M:%S",
        "%d.%m.%Y %H:%M",
        "%d.%m.%Y",
        "%Y-%m-%d",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).timestamp()
        except ValueError:
            continue
    return None


def parse_start_date_threshold(start_date_str: str) -> float | None:
    if not start_date_str:
        return None
    val = start_date_str.strip()
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(val, fmt).timestamp()
        except ValueError:
            continue
    return None


def message_sort_key(msg: dict):
    ts = msg.get("ts")
    if ts is not None:
        return (0, ts, msg.get("_seq", 0))
    return (1, float("inf"), msg.get("_seq", 0))


def make_data_uri(data: bytes, filename: str, max_bytes: int = 1_500_000) -> str | None:
    if not data or len(data) > max_bytes:
        return None
    ext = Path(filename).suffix.lower()
    if ext == ".webp":
        mime = "image/webp"
    elif ext == ".webm":
        mime = "video/webm"
    elif ext in (".png", ".jpg", ".jpeg", ".gif"):
        mime = mimetypes.guess_type(filename)[0] or "image/png"
    else:
        return None
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def parse_json_content(raw_bytes: bytes, source_name: str) -> list[dict]:
    data = json.loads(raw_bytes.decode("utf-8"))
    raw_messages = data.get("messages", []) if isinstance(data, dict) else []
    parsed = []

    for idx, m in enumerate(raw_messages):
        if m.get("type") != "message":
            continue

        sender = m.get("from") or m.get("from_id") or "Unknown"
        date_str = m.get("date") or ""
        ts = parse_timestamp(date_str, m.get("date_unixtime"))

        media_type = m.get("media_type")
        file_path = m.get("file") or ""
        sticker_emoji = m.get("sticker_emoji") or ""
        text = extract_json_text(m.get("text", "")).strip()

        is_sticker = (
            media_type == "sticker"
            or bool(sticker_emoji)
            or (file_path.lower().endswith((".webp", ".tgs", ".webm")) and "sticker" in file_path.lower())
        )

        if is_sticker:
            file_name = Path(file_path).name if file_path else ""
            sticker_key = " | ".join([part for part in [file_name or file_path, sticker_emoji] if part]) or "Sticker"
            display_text = f"[Sticker: {sticker_key}]"
        else:
            sticker_key = ""
            display_text = text if text else f"[{media_type or 'Media'}]"

        parsed.append(
            {
                "sender": sender,
                "date": date_str,
                "ts": ts,
                "is_sticker": is_sticker,
                "sticker_key": sticker_key,
                "sticker_file": file_path,
                "sticker_emoji": sticker_emoji,
                "text": text,
                "display_text": display_text,
                "source": source_name,
                "_seq": idx,
            }
        )

    return parsed


def html_file_order(filename: str) -> tuple[int, str]:
    base = Path(filename).name.lower()
    if base == "messages.html":
        return (1, base)
    match = re.match(r"^messages(\d+)\.html$", base)
    if match:
        return (int(match.group(1)), base)
    return (999999, base)


def parse_html_content(raw_bytes: bytes, source_name: str, seq_start: int = 0) -> list[dict]:
    soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "html.parser")
    msg_divs = soup.select("div.message.default")
    parsed = []
    current_sender = "Unknown"
    seq = seq_start

    for div in msg_divs:
        classes = div.get("class", [])
        if "service" in classes:
            continue

        from_name_el = div.select_one(".from_name")
        if from_name_el:
            name_candidate = " ".join(from_name_el.get_text(" ", strip=True).split())
            if name_candidate:
                current_sender = name_candidate
        elif "joined" not in classes and parsed:
            current_sender = parsed[-1]["sender"]

        date_el = div.select_one(".date")
        date_str = (date_el.get("title") or date_el.get_text(" ", strip=True)) if date_el else ""
        ts = parse_timestamp(date_str)

        sticker_wrap = div.select_one(".media_wrap.is_sticker, .media_sticker")
        sticker_link = div.select_one("a[href$='.webp'], a[href$='.tgs'], a[href$='.webm']")
        is_sticker = bool(sticker_wrap or sticker_link)

        text_el = div.select_one(".text")
        text = " ".join(text_el.get_text(" ", strip=True).split()) if text_el else ""

        if is_sticker:
            href = sticker_link.get("href", "") if sticker_link else ""
            file_name = Path(href).name if href else ""
            emoji_el = sticker_wrap.select_one(".emoji") if sticker_wrap else None
            emoji = emoji_el.get_text(" ", strip=True) if emoji_el else ""
            sticker_key = " | ".join([part for part in [file_name, emoji] if part]) or "Sticker (HTML)"
            display_text = f"[Sticker: {sticker_key}]"
            msg_text = ""
            file_path = href
        else:
            sticker_key = ""
            file_name = ""
            emoji = ""
            file_path = ""
            display_text = text if text else "[Media]"
            msg_text = text

        parsed.append(
            {
                "sender": current_sender,
                "date": date_str,
                "ts": ts,
                "is_sticker": is_sticker,
                "sticker_key": sticker_key,
                "sticker_file": file_path,
                "sticker_emoji": emoji,
                "text": msg_text,
                "display_text": display_text,
                "source": source_name,
                "_seq": seq,
            }
        )
        seq += 1

    return parsed


def load_messages_from_uploads(files) -> tuple[list[dict], list[str], dict[str, str]]:
    json_items = []
    html_items = []
    loaded_sources = []
    media_previews: dict[str, str] = {}
    seq_counter = 0

    for f in files:
        if not f or not f.filename:
            continue
        fname = f.filename
        lower_name = fname.lower()
        content = f.read()
        if not content:
            continue

        if lower_name.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                entries = [info for info in zf.infolist() if not info.is_dir()]
                entries.sort(key=lambda info: html_file_order(info.filename))

                for info in entries:
                    zname = Path(info.filename).name
                    zlower = zname.lower()
                    if zlower.endswith((".webp", ".webm", ".png", ".jpg", ".jpeg", ".gif")):
                        zdata = zf.read(info.filename)
                        uri = make_data_uri(zdata, zname)
                        if uri:
                            norm_rel = info.filename.replace("\\", "/").lstrip("./").lower()
                            media_previews[norm_rel] = uri
                            media_previews[zlower] = uri

                for info in entries:
                    zname = Path(info.filename).name
                    zlower = zname.lower()
                    if zlower.endswith(".json"):
                        zdata = zf.read(info.filename)
                        items = parse_json_content(zdata, f"{fname}:{zname}")
                        for it in items:
                            it["_seq"] = seq_counter
                            seq_counter += 1
                        json_items.extend(items)
                        loaded_sources.append(f"{fname} -> {zname}")
                    elif zlower.endswith(".html"):
                        zdata = zf.read(info.filename)
                        items = parse_html_content(zdata, f"{fname}:{zname}", seq_counter)
                        seq_counter += len(items)
                        html_items.extend(items)
                        loaded_sources.append(f"{fname} -> {zname}")

        elif lower_name.endswith(".json"):
            items = parse_json_content(content, fname)
            for it in items:
                it["_seq"] = seq_counter
                seq_counter += 1
            json_items.extend(items)
            loaded_sources.append(fname)

        elif lower_name.endswith(".html"):
            html_items.append((fname, content))

        elif lower_name.endswith((".webp", ".webm", ".png", ".jpg", ".jpeg", ".gif")):
            uri = make_data_uri(content, fname)
            if uri:
                media_previews[Path(fname).name.lower()] = uri

    html_items.sort(key=lambda pair: html_file_order(pair[0]))
    parsed_html = []
    for fname, content in html_items:
        items = parse_html_content(content, fname, seq_counter)
        seq_counter += len(items)
        parsed_html.extend(items)
        loaded_sources.append(fname)

    messages = json_items if json_items else parsed_html
    messages.sort(key=message_sort_key)
    return messages, loaded_sources, media_previews


def find_preview_for_msg(msg: dict, media_previews: dict[str, str]) -> str | None:
    sfile = (msg.get("sticker_file") or "").replace("\\", "/").lstrip("./").lower()
    if sfile and sfile in media_previews:
        return media_previews[sfile]
    base = Path(sfile).name if sfile else ""
    if base and base in media_previews:
        return media_previews[base]
    return None


def sticker_matches_query(msg: dict, query: str) -> bool:
    if not msg.get("is_sticker"):
        return False
    q = normalize_text(query)
    if not q:
        return True
    haystack = normalize_text(
        f"{msg.get('sticker_key', '')} {msg.get('sticker_file', '')} {msg.get('sticker_emoji', '')}"
    )
    return q in haystack


def phrase_matches(text: str, target_phrase: str, mode: str, extra_chars: int = 5) -> bool:
    norm_text = normalize_text(text)
    norm_phrase = normalize_text(target_phrase)
    if not norm_phrase or not norm_text:
        return False

    # Сообщение должно быть отдельным (с допуском +- extra_chars символов сверх длины фразы),
    # но при этом сохраняется выравнивание (регистр, пробелы, переносы строк) и сам факт наличия фразы.
    max_allowed_len = len(norm_phrase) + max(0, extra_chars)
    if len(norm_text) > max_allowed_len:
        return False

    if mode == "exact":
        return norm_text == norm_phrase
    return norm_phrase in norm_text


def attach_preview_fields(msg: dict | None) -> dict | None:
    if not msg:
        return None
    item = dict(msg)
    item["full_text"] = msg.get("display_text") or ""
    item["short_text"] = truncate_preview(item["full_text"], 30)
    return item


def analyze_game(
    messages: list[dict],
    sticker_query: str,
    phrase: str,
    match_mode: str,
    max_after_messages: int = 10,
    extra_chars: int = 5,
    start_ts: float | None = None,
    media_previews: dict[str, str] | None = None,
) -> dict:
    media_previews = media_previews or {}
    max_after_messages = max(1, min(max_after_messages, 200))
    extra_chars = max(0, min(extra_chars, 200))

    filtered_messages = []
    for m in messages:
        if start_ts is not None and m.get("ts") is not None and m["ts"] < start_ts:
            continue
        filtered_messages.append(m)

    sticker_counts = Counter()
    sticker_meta: dict[str, dict] = {}
    for m in filtered_messages:
        if m.get("is_sticker"):
            key = m["sticker_key"]
            sticker_counts[key] += 1
            if key not in sticker_meta:
                preview = find_preview_for_msg(m, media_previews)
                fname = Path(m.get("sticker_file") or "").name or key
                ext = Path(fname).suffix.lower()
                sticker_meta[key] = {
                    "key": key,
                    "label": fname,
                    "emoji": m.get("sticker_emoji") or "",
                    "preview": preview,
                    "is_video": ext == ".webm" and bool(preview),
                    "is_image": bool(preview) and ext != ".webm",
                }

    stickers_list = []
    for key, count in sticker_counts.most_common():
        item = dict(sticker_meta[key])
        item["count"] = count
        stickers_list.append(item)

    selected_query = sticker_query.strip()
    if not selected_query and stickers_list:
        selected_query = stickers_list[0]["key"]

    selected_sticker_info = next(
        (
            st
            for st in stickers_list
            if st["key"] == selected_query
            or sticker_matches_query(
                {
                    "is_sticker": True,
                    "sticker_key": st["key"],
                    "sticker_file": st["label"],
                    "sticker_emoji": st["emoji"],
                },
                selected_query,
            )
        ),
        None,
    )

    participants = []
    for m in filtered_messages:
        s = m.get("sender")
        if s and s not in participants:
            participants.append(s)

    rounds = []
    wins = Counter()
    no_answer_rounds = 0
    round_num = 0

    for i, msg in enumerate(filtered_messages):
        if not sticker_matches_query(msg, selected_query):
            continue

        round_num += 1
        sticker_sender = msg["sender"]
        sticker_time = msg["date"] or "—"

        window_msgs = []
        for j in range(i + 1, len(filtered_messages)):
            nxt = filtered_messages[j]
            if sticker_matches_query(nxt, selected_query):
                break
            window_msgs.append(nxt)
            if len(window_msgs) >= max_after_messages:
                break

        winner = None
        winning_msg = None
        messages_until_win = None
        seconds_until_win = None

        for step_idx, nxt in enumerate(window_msgs, start=1):
            if not nxt["is_sticker"] and phrase_matches(nxt["text"], phrase, match_mode, extra_chars=extra_chars):
                winner = nxt["sender"]
                winning_msg = nxt
                messages_until_win = step_idx
                if msg.get("ts") is not None and nxt.get("ts") is not None:
                    seconds_until_win = max(0, int(nxt["ts"] - msg["ts"]))
                break

        first_after = window_msgs[0] if len(window_msgs) >= 1 else None
        second_after = window_msgs[1] if len(window_msgs) >= 2 else None

        if winner:
            wins[winner] += 1
        else:
            no_answer_rounds += 1

        rounds.append(
            {
                "round": round_num,
                "sticker_sender": sticker_sender,
                "sticker_key": msg["sticker_key"],
                "sticker_time": sticker_time,
                "first_after": attach_preview_fields(first_after),
                "second_after": attach_preview_fields(second_after),
                "checked_count": len(window_msgs),
                "winner": winner,
                "winning_time": winning_msg["date"] if winning_msg else None,
                "winning_text": winning_msg["text"] if winning_msg else None,
                "winning_short_text": truncate_preview(winning_msg["text"], 30) if winning_msg else None,
                "messages_until_win": messages_until_win,
                "seconds_until_win": seconds_until_win,
            }
        )

    total_decided = sum(wins.values())
    scoreboard = []
    for p in participants:
        w = wins[p]
        if w <= 0:
            continue
        pct = round((w / total_decided) * 100, 1) if total_decided > 0 else 0.0
        scoreboard.append({"player": p, "wins": w, "percent": pct})

    scoreboard.sort(key=lambda item: (-item["wins"], item["player"]))

    leader = None
    if len(scoreboard) >= 2 and scoreboard[0]["wins"] == scoreboard[1]["wins"]:
        leader = "__DRAW__"
    elif len(scoreboard) >= 1:
        leader = scoreboard[0]["player"]

    return {
        "selected_query": selected_query,
        "selected_sticker_info": selected_sticker_info,
        "phrase": phrase,
        "match_mode": match_mode,
        "max_after_messages": max_after_messages,
        "extra_chars": extra_chars,
        "total_messages": len(filtered_messages),
        "stickers_list": stickers_list,
        "total_rounds": len(rounds),
        "total_decided": total_decided,
        "no_answer_rounds": no_answer_rounds,
        "scoreboard": scoreboard,
        "leader": leader,
        "rounds": rounds,
    }


@app.route("/", methods=["GET", "POST"])
def index():
    result = None
    sources = []
    error_code = None
    error_detail = ""

    default_phrase = "чіпі чіпі чапа чапа"
    default_mode = "contains"
    default_sticker = ""
    default_start_date = ""
    default_max_msgs = 10
    default_extra_chars = 5
    default_lang = "ru"
    default_theme = "light"

    if request.method == "POST":
        phrase = request.form.get("phrase", default_phrase).strip() or default_phrase
        match_mode = request.form.get("match_mode", default_mode)
        sticker_query = request.form.get("sticker_query", "").strip()
        start_date_str = request.form.get("start_date", "").strip()
        default_lang = request.form.get("lang", default_lang) if request.form.get("lang") in ("ru", "en") else "ru"
        default_theme = request.form.get("theme", default_theme) if request.form.get("theme") in ("light", "dark") else "light"

        try:
            max_msgs = int(request.form.get("max_after_messages", default_max_msgs))
        except ValueError:
            max_msgs = default_max_msgs
        max_msgs = max(1, min(max_msgs, 200))

        try:
            extra_chars = int(request.form.get("extra_chars", default_extra_chars))
        except ValueError:
            extra_chars = default_extra_chars
        extra_chars = max(0, min(extra_chars, 200))

        default_phrase = phrase
        default_mode = match_mode
        default_sticker = sticker_query
        default_start_date = start_date_str
        default_max_msgs = max_msgs
        default_extra_chars = extra_chars

        start_ts = parse_start_date_threshold(start_date_str)
        if start_date_str and start_ts is None:
            error_code = "bad_date"
        else:
            uploaded_files = request.files.getlist("export_files")
            valid_files = [f for f in uploaded_files if f and f.filename]

            if not valid_files:
                error_code = "no_files"
            else:
                try:
                    messages, sources, media_previews = load_messages_from_uploads(valid_files)
                    if not messages:
                        error_code = "empty_messages"
                    else:
                        result = analyze_game(
                            messages=messages,
                            sticker_query=sticker_query,
                            phrase=phrase,
                            match_mode=match_mode,
                            max_after_messages=max_msgs,
                            extra_chars=extra_chars,
                            start_ts=start_ts,
                            media_previews=media_previews,
                        )
                        if not default_sticker and result["selected_query"]:
                            default_sticker = result["selected_query"]
                except Exception as exc:
                    error_code = "parse_error"
                    error_detail = str(exc)

    return render_template(
        "index.html",
        result=result,
        sources=sources,
        error_code=error_code,
        error_detail=error_detail,
        default_phrase=default_phrase,
        default_mode=default_mode,
        default_sticker=default_sticker,
        default_start_date=default_start_date,
        default_max_msgs=default_max_msgs,
        default_extra_chars=default_extra_chars,
        default_lang=default_lang,
        default_theme=default_theme,
    )


if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
