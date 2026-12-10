import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# ── 출처 1: 닌텐도 코리아 공식 뉴스 (대상 게임·닌텐도 공지만 전송) ──
OFFICIAL_URL = "https://www.nintendo.com/kr/news"
OFFICIAL_SOURCE = "닌텐도 코리아 공식"
OFFICIAL_MAX_AGE_DAYS = 2   # 오늘·어제 날짜 공지만 전송

# ── 출처 2: 한국닌텐도 공식 유튜브 (중요한 영상만 전송) ──
YOUTUBE_CHANNEL_ID = "UCRCK5FCJtomQT3b88jXI_DA"
YOUTUBE_FEED_URL = (
    f"https://www.youtube.com/feeds/videos.xml?channel_id={YOUTUBE_CHANNEL_ID}"
)
YOUTUBE_SOURCE = "한국닌텐도 유튜브"
YOUTUBE_MAX_AGE_HOURS = 24
# 제목에 이 단어가 있으면 유튜브·공지 모두 무조건 제외 (CM·광고)
# CM·CF는 영문자와 붙어 있지 않으면 잡는다: "커비CM", "CM오카리나편", "TV-CM", "CM(Long Ver.)"
# (대문자만: "30cm", "CMS" 같은 다른 단어는 제외하지 않음)
AD_PATTERN = re.compile(r"(?<![A-Za-z])(?:CM|CF)(?![A-Za-z])")
AD_WORDS = re.compile(r"광고|TVCM|TV\s*SPOT|COMMERCIAL", re.IGNORECASE)
# 다이렉트 본편: "Nintendo Direct 2026.9.9", "젤다의 전설 40주년 Direct 2026.9.8"
DIRECT_PATTERN = re.compile(r"Direct\s*\d{4}\.\d{1,2}\.\d{1,2}", re.IGNORECASE)
# 다이렉트 개별 클립: "스타폭스 [Nintendo Direct 2026.9.9]", "... 【... Direct 2026.9.8】"
DIRECT_CLIP_PATTERN = re.compile(r"[\[【][^\]】]*Direct[^\]】]*[\]】]", re.IGNORECASE)

# ── 출처 3: 본체 시스템 업데이트 (새 버전이 나오면 바로 전송) ──
SYSTEM_UPDATE_PAGES = [
    ("Nintendo Switch 2", "https://support.nintendo.com/kr/switch2/update/index.html"),
]
SYSTEM_UPDATE_SOURCE = "닌텐도 서포트"
SYSTEM_UPDATE_MAX_AGE_DAYS = 7
# "23.0.0 (2026년 9월 10일 배포)" / "21.0.1（2025년 11월 25일 배포 시작）" / "22.0.0 (2026 3월 17일 배포)"
VERSION_PATTERN = re.compile(
    r"(\d{1,2}\.\d{1,2}\.\d{1,2})\s*[(（]\s*(\d{4})\s*년?\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일\s*배포[^)）]*[)）]"
)

SEEN_FILE = "seen.json"
MAX_SEEN = 10000
# 한쪽 제목이 다른 쪽에 통째로 들어있는 확실한 중복만 바로 거르고, 나머지는 AI가 판단
SIMILARITY = 1.0
DEDUP_HOURS = 168
LOG_FILE = "log.md"
MAX_LOG_LINES = 2000
KST = timezone(timedelta(hours=9))

# 계정에서 사용 가능한 실제 Anthropic 모델 ID인지 확인하세요.
AI_MODEL = "claude-haiku-5-5"
AI_MAX_TITLES = 100

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
CHANNEL_IDS = [
    c.strip()
    for c in os.environ.get("DISCORD_CHANNEL_IDS", "").split(",")
    if c.strip()
]
BOT_UA = "DiscordBot (https://github.com/summer-o3o/nintendo-news-bot, 1.0)"
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()

# 닌텐도 서포트 페이지는 봇 표시가 있는 접속을 막아서(403) 일반 브라우저로 접속
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)

ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"


def fetch(url):
    last_error = None

    for attempt in range(3):
        req = urllib.request.Request(
            url, headers={"User-Agent": BROWSER_UA}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return response.read()
        except Exception as exc:
            last_error = exc
            print(f"요청 실패 ({attempt + 1}/3) {url[:40]}: {exc}")
            time.sleep(5)

    raise last_error


def parse_official(html):
    """닌텐도 코리아 뉴스 목록 페이지에서 공지 목록을 뽑는다."""
    items = []
    blocks = re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', html, re.S)

    for href, block in blocks:
        # 공지 카드만 (메뉴 등 다른 링크는 제목 칸이 없음)
        if "ncmn-softUnit__name" not in block:
            continue

        title_m = re.search(r'ncmn-softUnit__name">(.*?)</div>', block, re.S)
        # "2026.11.30" 말고 "2026.12.4"처럼 한 자리 월·일도 있음
        date_m = re.search(r'(\d{4})\.(\d{1,2})\.(\d{1,2})', block)
        img_m = re.search(r'background-image:url\(([^)]+)\)', block)

        if not title_m:
            continue

        title = re.sub(r"<[^>]+>", "", title_m.group(1))
        title = (title.replace("&amp;", "&").replace("&quot;", '"')
                 .replace("&#x27;", "'").replace("&lt;", "<").replace("&gt;", ">").strip())

        dt = None
        if date_m:
            y, mth, d = map(int, date_m.groups())
            dt = datetime(y, mth, d, tzinfo=KST)

        image = None
        if img_m:
            image = img_m.group(1).replace("&amp;", "&").strip("'\"")
            image = image.split("?")[0] + "?w=1200&fm=jpg"

        # 뉴스 기사 말고 게임 페이지·유튜브·포켓몬코리아로 바로 가는 공지도 있음
        href = href.replace("&amp;", "&").strip()
        link = "https://www.nintendo.com" + href if href.startswith("/") else href
        article = re.match(r"/kr/news/article/([A-Za-z0-9]+)", href)
        # 기사 밖 링크는 같은 주소가 새 공지에 다시 쓰이기도 해서
        # (예: 포켓몬코리아 DLC 페이지) 제목까지 넣어 구분한다
        item_id = "NK:" + article.group(1) if article else f"NL:{link}|{title}"

        items.append({
            "id": item_id,
            "kind": "official",
            "title": title,
            "link": link,
            "image": image,
            "ts": None,
            "dt": dt,
            "source": OFFICIAL_SOURCE,
        })

    return items


def parse_youtube(xml_bytes):
    """유튜브 채널 RSS(Atom)에서 영상 목록을 뽑는다."""
    root = ET.fromstring(xml_bytes)
    items = []

    for entry in root.findall(f"{ATOM}entry"):
        video_id = (entry.findtext(f"{YT}videoId") or "").strip()
        title = (entry.findtext(f"{ATOM}title") or "").strip()
        published = entry.findtext(f"{ATOM}published")

        if not video_id or not title:
            continue

        link_el = entry.find(f"{ATOM}link")
        link = link_el.get("href") if link_el is not None else ""
        link = link or f"https://www.youtube.com/watch?v={video_id}"

        thumb = entry.find(f"{MEDIA}group/{MEDIA}thumbnail")
        image = thumb.get("url") if thumb is not None else None
        image = image or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"

        description = (
            entry.findtext(f"{MEDIA}group/{MEDIA}description") or ""
        ).strip()

        dt = None
        ts = None
        if published:
            try:
                dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
                ts = dt.isoformat()
            except ValueError:
                pass

        items.append({
            "id": "YT:" + video_id,
            "kind": "youtube",
            "title": title,
            "link": link,
            "image": image,
            "description": description,
            "ts": ts,
            "dt": dt,
            "source": YOUTUBE_SOURCE,
        })

    return items


def html_to_text(html):
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    html = re.sub(r"<br\s*/?>|</(p|li|div|h\d)>", "\n", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
            .replace("&#x27;", "'").replace("&lt;", "<").replace("&gt;", ">"))
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def parse_system_update(console, url, html):
    """서포트 페이지에서 가장 최신 시스템 버전 하나를 뽑는다."""
    text = html_to_text(html)
    matches = list(VERSION_PATTERN.finditer(text))

    if not matches:
        return []

    def version_key(m):
        return tuple(int(x) for x in m.group(1).split("."))

    top = max(version_key(m) for m in matches)

    def notes_of(m):
        # 다음 버전 제목이 나오기 전까지가 변경 내용
        following = [x.start() for x in matches if x.start() > m.end()]
        end = min(following) if following else m.end() + 800
        lines = []
        for line in text[m.end():end].splitlines():
            line = line.strip(" -・•")
            # 변경 내용이 끝나고 주의사항·안내가 시작되면 멈춤
            if "주의" in line or line.startswith(("본체 업데이트", "업데이트 내역")):
                break
            # 소제목이나 버전 번호만 있는 줄은 건너뜀
            if (len(line) <= 3 or re.fullmatch(r"\d+\.\d+\.\d+", line)
                    or line in ("업데이트 내용",) or line.startswith("이전 버전에서")):
                continue
            lines.append(f"• {line}")
        return "\n".join(lines)[:700]

    # 같은 버전이 "현재 버전" 안내와 본문 제목에 두 번 나올 수 있어 내용이 긴 쪽을 씀
    latest, notes = max(
        ((m, notes_of(m)) for m in matches if version_key(m) == top),
        key=lambda pair: len(pair[1]),
    )
    version = latest.group(1)
    y, mth, d = (int(latest.group(i)) for i in (2, 3, 4))

    return [{
        "id": f"SU:{console}:{version}",
        "kind": "system",
        "title": f"{console} 시스템 업데이트 {version}",
        "link": url,
        "image": None,
        "summary": notes,
        "ts": None,
        "dt": datetime(y, mth, d, tzinfo=KST),
        "source": SYSTEM_UPDATE_SOURCE,
    }]


def load_seen():
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception as exc:
            print(f"seen.json을 읽지 못했습니다: {exc}")

    return None


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen[-MAX_SEEN:], f, ensure_ascii=False, indent=0)


def normalize(title):
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|【[^】]*】", " ", title)
    text = re.sub(r"[^0-9a-zA-Z가-힣]", "", text).lower()

    for word in ("닌텐도", "nintendo", "스위치", "switch"):
        text = text.replace(word, "")

    return text


def bigrams(text):
    return {text[i:i + 2] for i in range(len(text) - 1)} or {text}


def similar(a, b):
    set_a, set_b = bigrams(a), bigrams(b)
    return len(set_a & set_b) / max(1, min(len(set_a), len(set_b)))


def recent_titles(seen, cutoff):
    result = []

    for entry in seen:
        if isinstance(entry, str) and entry.startswith("T:"):
            try:
                parts = entry[2:].split("|", 2)
                sent_at = datetime.fromisoformat(parts[0])

                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=timezone.utc)

                if sent_at >= cutoff:
                    normalized_title = parts[1]
                    original_title = (
                        parts[2] if len(parts) > 2 else parts[1]
                    )
                    result.append((normalized_title, original_title))

            except (ValueError, IndexError):
                continue

    return result


def write_log(date_str, block):
    """log.md 맨 위에 실행 기록을 추가한다. 같은 날짜면 그 날짜 제목 아래에 붙인다."""
    if not block:
        return

    old = []

    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, encoding="utf-8") as f:
            old = f.read().splitlines()

        if old and old[0].startswith("# "):
            old = old[2:]

    date_header = f"## 📅 {date_str}"
    entry = block + [""]

    if old and old[0] == date_header:
        body = old[:2] + entry + old[2:]
    elif old:
        # 날짜가 바뀌면 이전 날짜와 구분선으로 나눔
        body = [date_header, ""] + entry + ["---", ""] + old
    else:
        body = [date_header, ""] + entry

    header = ["# 닌텐도 뉴스 봇 실행 기록", ""]
    body = body[:MAX_LOG_LINES]

    with open(LOG_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(header + body).rstrip() + "\n")


DUPLICATE_RULES = (
    "[중복 판별]\n"
    "제목의 단어가 같은지만 비교하지 말고 같은 사건인지 판단한다.\n"
    "인물, 사건 종류, 핵심 사실, 발표 내용, 대상이 같으면 중복이다.\n"
    "같은 발표를 공지와 영상으로 각각 알리는 경우도 중복이다.\n"
    "본체 시스템 업데이트 알림과, 같은 업데이트의 새 기능을 소개하는 공지·영상도 중복이다.\n"
    "닌텐도 다이렉트 방송과, 그 방송 내용을 정리한 공지도 중복이다.\n"
    "다음은 별개의 소식이다.\n"
    "- 같은 게임이라도 사건 자체가 다른 소식 (출시일 확정과 출시 연기, 새 DLC 공개)\n"
    "- 행사·방송의 일정 예고와, 그 행사에서 실제로 발표된 내용\n"
    "- 기존 소식에 없던 중요한 신규 사실이 핵심인 후속 소식\n"
    "같은 사건인지 애매하면 가장 가까운 번호를 출력한다.\n\n"
)

GAME_RULES = (
    "[대상 게임]\n"
    "아래 두 종류의 게임에 관한 소식만 보낸다. 그 밖의 게임 소식은 전부 L.\n"
    "1. 닌텐도 독점 게임: 닌텐도가 만들거나 내는 게임과 포켓몬 게임 "
    "(마리오, 젤다, 포켓몬, 커비, 동물의 숲, 스플래툰, 스매시브라더스, 동키콩, "
    "메트로이드, 파이어 엠블렘, 제노블레이드, 피크민, 스타폭스 등)\n"
    "2. 전 세계에서 엄청나게 팔린 초대형 게임: 엘든링, GTA, 콜 오브 듀티, "
    "몬스터헌터, 마인크래프트, 파이널 판타지, 바이오하자드처럼 "
    "게임을 잘 모르는 사람도 이름을 아는 수준의 게임\n"
    "L: 위에 해당하지 않는 게임은 서드파티 독점작이든 인기 인디 게임이든 "
    "유명 시리즈의 외전이든 전부 L.\n"
    "소식 종류에 따른 구분:\n"
    "- 1번 닌텐도 독점 게임: 신작 소식과 업데이트 소식 모두 대상이다.\n"
    "- 2번 초대형 게임: 신작 소식(첫 공개, 발매일 발표, 발매, 런칭 트레일러)만 대상이다. "
    "이미 나온 게임의 업데이트, DLC, 시즌, 이벤트, 콜라보 소식은 L.\n"
    "애매하면 L.\n\n"
)

YOUTUBE_RULES = (
    "[중요도 판별]\n"
    "이 영상은 한국닌텐도 공식 유튜브 채널에 새로 올라온 영상이다.\n"
    "먼저 [대상 게임]인지 보고, 대상 게임이 아니면 L.\n"
    "대상 게임이면 유저가 알림을 보고 '오, 새 소식이네?' 하고 눌러 볼 만한지 판단한다.\n"
    "0 (대상 게임의 새 소식):\n"
    "- 새 트레일러 (첫 공개, 2nd·3rd 트레일러, 파이널 트레일러, 발매일 발표, 신규 정보 공개)\n"
    "- 소개 영상, 발매 소식, 런칭 트레일러\n"
    "- 업데이트 소개 영상 (Ver. 업데이트, 무료 업데이트, 신규 코스·캐릭터·모드 추가)\n"
    "- 유료 추가 콘텐츠(DLC), 익스팬션 패스 공개\n"
    "- 닌텐도 다이렉트 같은 발표 방송의 예고\n"
    "- 새 하드웨어나 한정판·특별 디자인 본체, 컨트롤러, 아미보 공개\n"
    "L (대상 게임이어도 보내지 않음):\n"
    "- 초대형 서드파티 게임의 플레이·스토리·캠페인 트레일러처럼 이미 알려진 내용의 반복\n"
    "- BGM, 음악, 메이킹, 인터뷰, 개발자 소개, 오프닝 무비\n"
    "- 사용법, 다운로드 버전 안내 같은 가이드 영상\n"
    "- 콜라보, 이벤트, 굿즈, 체험판 홍보\n"
    "- CM, TV 광고, 광고 영상\n"
    "- '~를 즐겨 보세요'처럼 본체나 기존 게임을 홍보만 하는 영상\n\n"
    "예시:\n"
    "별의 커비 월드 비욘드 2nd 트레일러 -> 0\n"
    "마리오 카트 월드 Ver.1.9.0 업데이트 소개 영상 -> 0\n"
    "콜 오브 듀티: 모던 워페어 4 | Nintendo Switch 2 Trailer -> 0\n"
    "Nintendo Switch 2 | 몬스터헌터 와일즈 - 런칭 트레일러 -> 0\n"
    "파이어 엠블렘 만자천홍 익스팬션 패스 첫 공개 영상 -> 0\n"
    "Nintendo Switch 2 마리오 카트 월드 스페셜 에디션 본체 공개 -> 0\n"
    "젤다의 전설 시간의 오카리나 소개 영상 -> 0\n"
    "『드래곤 퀘스트 몬스터즈 4 메마른 나라의 비앙카와 플로라』 파이널 트레일러 -> L\n"
    "[물거품의 유크로니아] 소개 영상 -> L\n"
    "왈츠앤잼(Waltz and Jam) 발매! -> L\n"
    "'ELDEN RING 빛바랜 자 에디션' 게임 플레이 트레일러 -> L\n"
    "Minecraft 업데이트 공개 -딥 프리즈에서 얼음 세계를 탐험하세요 -> L\n"
    "진화한 Nintendo Switch 2에서 포켓몬 게임을 즐겨 보세요! -> L\n"
    "마리오 카트 월드 BGM 레코딩 영상 「메인 테마」 -> L\n"
    "다운로드 버전 소프트웨어 안내: 본체 저장 메모리 빈 용량을 늘리는 방법 -> L\n\n"
)

OFFICIAL_RULES = (
    "[전송 판별]\n"
    "이 소식은 닌텐도 코리아 홈페이지의 공식 공지다.\n"
    "0 (보냄):\n"
    "- [대상 게임]에 관한 공지 (발매, 발매일, 업데이트, DLC, 이벤트, 세트 상품 등)\n"
    "- 특정 게임과 무관한 닌텐도 공지 (본체·하드웨어, 시스템, Nintendo Switch Online, "
    "수리·가격·서비스 안내, 닌텐도 행사)\n"
    "- 닌텐도 e숍 할인·세일 행사 공지 (서드파티 모음 세일이어도 보냄)\n"
    "L (보내지 않음):\n"
    "- [대상 게임]이 아닌 게임에 관한 공지\n"
    "- 여러 서드파티 신작을 모아 소개하는 공지 (e숍 신작 정보 등)\n"
    "- CM, TV 광고, 광고 영상 공개를 알리는 공지\n\n"
    "예시:\n"
    "「Pokémon Pokopia 익스팬션 패스」 제2탄의 최신 정보 공개! -> 0\n"
    "『별의 커비 월드 비욘드』의 발매가 2027년 3월 4일로 결정되었습니다. -> 0\n"
    "『Monster Hunter Wilds』 오늘 발매! -> 0\n"
    "Nintendo Switch 2 / Nintendo Switch 본체의 수리 가격 개정에 대해서 -> 0\n"
    "『드래곤 퀘스트 몬스터즈 4 메마른 나라의 비앙카와 플로라』 오늘 발매! -> L\n"
    "『마인크래프트』 무료 업데이트 「딥 프리즈」 배포 시작! -> L\n"
    "소프트웨어 메이커 라인업 세일! -> 0\n"
    "닌텐도 e숍 신작 소프트웨어 정보 -> L\n\n"
)


def ai_ask(prompt):
    """AI에게 묻고 답 문자열(대문자)을 돌려준다. 실패하면 None."""
    body = json.dumps({
        "model": AI_MODEL,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        method="POST",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            data = json.load(response)
    except Exception as exc:
        print(f"AI 판단 실패, 발송을 보류합니다: {exc}")
        return None

    answer = "".join(
        block.get("text", "")
        for block in data.get("content", [])
        if block.get("type") == "text"
    ).strip().upper()

    return re.sub(r"^[`\s]+|[`\s]+$", "", answer)


def ai_duplicate(title, recent, description=""):
    """
    1단계: 중복만 판단한다. (전송 여부 판단과 섞지 않아야 중복을 덜 놓친다)
    반환값: ('dup', 기존 제목) / ('new', None) / ('error', None)
    """
    if not recent:
        return "new", None

    recent = recent[-AI_MAX_TITLES:]
    listing = "\n".join(
        f"{index + 1}. {original_title}"
        for index, (_, original_title) in enumerate(recent)
    )

    prompt = (
        "너는 닌텐도 소식의 엄격한 중복 판별기다.\n"
        "같은 소식이 디스코드에 두 번 올라가는 것을 반드시 막아야 한다.\n"
        "새 소식이 기존 발송 목록의 소식과 같은 사건인지만 판단한다.\n\n"
        + DUPLICATE_RULES
        + "반드시 아래 중 하나만 출력하라.\n"
        "숫자 = 기존 발송 목록에서 같은 사건인 소식의 번호\n"
        "0 = 목록에 같은 사건이 없는 새로운 소식\n"
        "설명, 마크다운, 따옴표 없이 판정값 하나만 출력하라.\n\n"
        f"기존 발송 목록:\n{listing}\n\n"
        f"새 소식 제목:\n{title}\n"
    )
    if description:
        prompt += f"\n새 소식 설명 (참고용):\n{description[:300]}\n"

    answer = ai_ask(prompt)
    if answer is None:
        return "error", None

    match = re.match(r"\d+", answer)
    if not match:
        print(f"AI가 예상하지 못한 답변을 반환했습니다 (중복 판단): {answer!r}")
        return "error", None

    number = int(match.group())
    if number == 0:
        return "new", None
    if 1 <= number <= len(recent):
        return "dup", recent[number - 1][1]
    # 목록에 없는 번호: 중복이라고 본 것이므로 보내지 않음
    return "dup", f"(AI가 없는 번호 {number}를 답함)"


def ai_important(title, kind, description=""):
    """
    2단계: 보낼 소식인지 판단한다. (kind: "youtube" 또는 "official")
    반환값: ('new', None) / ('low', None) / ('error', None)
    """
    if kind == "official":
        task = (
            "너는 닌텐도 소식의 뉴스 큐레이터다.\n"
            + GAME_RULES
            + OFFICIAL_RULES
            + "반드시 아래 중 하나만 출력하라.\n"
            "0 = 보낼 소식\n"
            "L = 보내지 않을 소식\n"
        )
    else:
        task = (
            "너는 닌텐도 전문 유튜버들을 위한 뉴스 큐레이터다.\n"
            + GAME_RULES
            + YOUTUBE_RULES
            + "반드시 아래 중 하나만 출력하라.\n"
            "0 = 보낼 영상\n"
            "L = 보내지 않을 영상\n"
        )

    prompt = (
        task
        + "설명, 마크다운, 따옴표 없이 판정값 하나만 출력하라.\n\n"
        f"새 소식 제목:\n{title}\n"
    )
    if description:
        prompt += f"\n영상 설명 (참고용):\n{description[:300]}\n"

    answer = ai_ask(prompt)
    if answer is None:
        return "error", None
    if answer.startswith("L"):
        return "low", None
    if answer.startswith("0"):
        return "new", None

    print(f"AI가 예상하지 못한 답변을 반환했습니다 (전송 판단): {answer!r}")
    return "error", None


def ai_check(title, recent, kind, description=""):
    """
    kind: "official", "youtube", "direct"(중복만 판단)
    반환값:
    ('dup', 기존 제목): 같은 사건
    ('low', None): 보내지 않을 소식 (대상 게임 아님, 중요하지 않은 영상)
    ('new', None): 보낼 소식
    ('error', None): AI 검사 실패
    """
    if not ANTHROPIC_API_KEY:
        print("ANTHROPIC_API_KEY가 없어 AI 검사를 할 수 없습니다.")
        return "error", None

    verdict, match = ai_duplicate(title, recent, description)
    if verdict != "new" or kind == "direct":
        return verdict, match

    return ai_important(title, kind, description)


def make_embed(item):
    embed = {
        "title": item["title"][:256],
        "url": item["link"],
        "footer": {"text": item["source"]},
    }

    if item["kind"] == "official":
        embed["author"] = {"name": "📢 닌텐도 공식 공지"}
        embed["color"] = 0xFFC400
    elif item["kind"] == "system":
        embed["author"] = {"name": "🔧 본체 시스템 업데이트"}
        embed["color"] = 0x00C3E3
    else:
        embed["author"] = {"name": "▶️ 한국닌텐도 유튜브"}
        embed["color"] = 0xE60012

    if item.get("summary"):
        embed["description"] = item["summary"][:1000]

    if item["image"]:
        embed["image"] = {"url": item["image"]}

    if item["ts"]:
        embed["timestamp"] = item["ts"]

    return embed


def post(url, payload, headers):
    body = json.dumps(payload).encode("utf-8")

    for _ in range(3):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", **headers},
        )

        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                response.read()
            return True

        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")

            if exc.code == 429:
                try:
                    wait = float(json.loads(detail).get("retry_after", 2))
                except Exception:
                    wait = 2

                time.sleep(wait + 0.5)
                continue

            print(f"전송 실패 {exc.code}: {detail[:300]}")
            return False

        except Exception as exc:
            print(f"전송 오류: {exc}")
            return False

    return False


def send(item):
    """
    하나 이상의 채널에 전송되면 True.
    일부 채널만 실패해도 다시 보내지 않는다. (성공한 채널에 같은 소식이 또 올라가는 것을 막기 위해)
    실패한 채널 수는 item["send_failed"]에 남긴다.
    """
    payload = {"embeds": [make_embed(item)]}
    succeeded = 0
    failed = 0

    if WEBHOOK_URL:
        if post(WEBHOOK_URL, payload, {"User-Agent": "news-bot"}):
            succeeded += 1
        else:
            failed += 1

    for channel_id in CHANNEL_IDS:
        channel_success = post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            payload,
            {
                "Authorization": f"Bot {BOT_TOKEN}",
                "User-Agent": BOT_UA,
            },
        )
        if channel_success:
            succeeded += 1
        else:
            failed += 1
            print(f"채널 {channel_id} 전송 실패")

    item["send_failed"] = failed
    return succeeded > 0


def partial_note(item):
    failed = item.get("send_failed", 0)
    return f" (⚠️ {failed}개 채널 전송 실패, 중복 방지를 위해 재전송 안 함)" if failed else ""


def is_ad(title):
    """CM·광고 소식인지 (유튜브 영상, 공식 공지 공통)."""
    return bool(AD_PATTERN.search(title) or AD_WORDS.search(title))


def youtube_skip_reason(item):
    """규칙으로 바로 거를 유튜브 영상이면 이유를, 아니면 None."""
    title = item["title"]

    if "/shorts/" in item["link"]:
        return "🎞️ 쇼츠"

    if is_ad(title):
        return "📺 CM·광고"

    if "#shorts" in title.lower():
        return "🎞️ 쇼츠"

    if DIRECT_CLIP_PATTERN.search(title):
        return "🎬 다이렉트 개별 영상"

    return None


def main():
    if not WEBHOOK_URL and not (BOT_TOKEN and CHANNEL_IDS):
        sys.exit(
            "DISCORD_WEBHOOK_URL 또는 "
            "DISCORD_BOT_TOKEN + DISCORD_CHANNEL_IDS를 설정해 주세요."
        )

    if not ANTHROPIC_API_KEY:
        sys.exit(
            "중복 방지를 위해 ANTHROPIC_API_KEY가 필요합니다. "
            "환경변수를 설정해 주세요."
        )

    now = datetime.now(timezone.utc)
    local_now = now.astimezone(KST)
    log_date = local_now.strftime("%Y-%m-%d")
    log_time = local_now.strftime("%H:%M")

    # ── 두 출처 가져오기 (하나가 실패해도 다른 하나는 진행) ──
    official_items = []
    try:
        official_items = parse_official(fetch(OFFICIAL_URL).decode("utf-8", "replace"))
        print(f"닌텐도 공식 뉴스 {len(official_items)}개 확인")
    except Exception as exc:
        print(f"닌텐도 공식 뉴스를 가져오지 못했습니다: {exc}")

    youtube_items = []
    try:
        youtube_items = parse_youtube(fetch(YOUTUBE_FEED_URL))
        print(f"한국닌텐도 유튜브 영상 {len(youtube_items)}개 확인")
    except Exception as exc:
        print(f"한국닌텐도 유튜브를 가져오지 못했습니다: {exc}")

    system_items = []
    for console, url in SYSTEM_UPDATE_PAGES:
        try:
            found = parse_system_update(console, url, fetch(url).decode("utf-8", "replace"))
            print(f"{console} 시스템 버전 확인: {found[0]['title'] if found else '찾지 못함'}")
            system_items += found
        except Exception as exc:
            print(f"{console} 시스템 업데이트 페이지를 가져오지 못했습니다: {exc}")

    if not official_items and not youtube_items and not system_items:
        print("가져온 소식이 없어 이번 실행은 건너뜁니다.")
        return

    seen = load_seen()
    first_lines = []

    if seen is None:
        save_seen([item["id"] for item in official_items + youtube_items + system_items])
        print("첫 실행: 지금 있는 소식을 기록만 했습니다.")
        write_log(log_date, [
            f"**{log_time}** · 🆕 첫 실행: 소식 "
            f"{len(official_items) + len(youtube_items) + len(system_items)}개를 기록만 함",
        ])
        return

    def has_prefix(prefix):
        return any(isinstance(e, str) and e.startswith(prefix) for e in seen)

    # 출처를 처음 읽는 경우: 지금 있는 것은 기록만 (도배 방지)
    if official_items and not has_prefix("NK:"):
        seen.extend(item["id"] for item in official_items)
        first_lines.append(
            f"- 🆕 닌텐도 공식 뉴스 첫 확인: 공지 {len(official_items)}개를 기록만 함"
        )
        official_items = []

    # 기사 밖 링크 공지의 ID 형식(NL:)을 처음 쓰는 경우: 지금 있는 것은 기록만
    link_items = [item for item in official_items if item["id"].startswith("NL:")]
    if link_items and not has_prefix("NL:"):
        seen.extend(item["id"] for item in link_items)
        first_lines.append(
            f"- 🆕 링크 공지 ID 형식 변경: 공지 {len(link_items)}개를 기록만 함"
        )
        official_items = [item for item in official_items if item not in link_items]

    if youtube_items and not has_prefix("YT:"):
        seen.extend(item["id"] for item in youtube_items)
        first_lines.append(
            f"- 🆕 한국닌텐도 유튜브 첫 확인: 영상 {len(youtube_items)}개를 기록만 함"
        )
        youtube_items = []

    if system_items and not has_prefix("SU:"):
        seen.extend(item["id"] for item in system_items)
        first_lines.append(
            "- 🆕 시스템 업데이트 첫 확인: "
            + ", ".join(item["title"] for item in system_items)
            + " 기록만 함"
        )
        system_items = []

    official_cutoff = (local_now - timedelta(days=OFFICIAL_MAX_AGE_DAYS - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    youtube_cutoff = now - timedelta(hours=YOUTUBE_MAX_AGE_HOURS)
    sent_titles = recent_titles(seen, now - timedelta(hours=DEDUP_HOURS))

    seen_set = set(seen)
    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    new_official = [i for i in official_items if i["id"] not in seen_set]
    new_youtube = [i for i in youtube_items if i["id"] not in seen_set]
    new_official.sort(key=lambda item: item["dt"] or min_dt)
    new_youtube.sort(key=lambda item: item["dt"] or min_dt)
    new_system = [i for i in system_items if i["id"] not in seen_set]
    system_cutoff = now - timedelta(days=SYSTEM_UPDATE_MAX_AGE_DAYS)
    # 같은 소식이면 영상을 우선한다: 영상을 공지보다 먼저 처리해서
    # 같은 소식의 공지는 중복으로 걸러지게 한다.
    new_items = new_system + new_youtube + new_official

    counts = {
        "old": 0, "rule": 0, "title_dup": 0, "ai_dup": 0, "low": 0, "held": 0,
    }
    sent_count = 0
    log = list(first_lines)

    for item in new_items:
        item_id = item["id"]
        kind = item["kind"]
        seen.append(item_id)
        label = f"{item['title']} · {item['source']}"

        if kind == "system":
            # 시스템 업데이트는 공식 정보라 판단 없이 바로 전송
            if item["dt"] < system_cutoff:
                counts["old"] += 1
                log.append(f"- ⏰ 지난 업데이트: {label}")
                continue

            if send(item):
                time.sleep(1.5)
                sent_count += 1
                # 같은 업데이트를 알리는 공지·영상이 중복으로 걸러지도록 기록
                system_title = normalize(item["title"])
                sent_titles.append((system_title, item["title"]))
                seen.append(f"T:{now.isoformat()}|{system_title}|{item['title']}")
                save_seen(seen)  # 중간에 멈춰도 다시 보내지 않도록 바로 저장
                log.append(f"- 🔧 업데이트 전송: {label}" + partial_note(item))
            else:
                seen.remove(item_id)
                counts["held"] += 1
                log.append(f"- ⚠️ 모든 채널 전송 실패로 보류: {label}")
            continue

        if kind == "official":
            if item["dt"] is None or item["dt"] < official_cutoff:
                counts["old"] += 1
                log.append(f"- ⏰ 지난 공지: {label}")
                continue

            if is_ad(item["title"]):
                counts["rule"] += 1
                log.append(f"- 📺 CM·광고 공지: {label}")
                continue
        else:
            if item["dt"] is None or item["dt"] < youtube_cutoff:
                counts["old"] += 1
                log.append(f"- ⏰ {YOUTUBE_MAX_AGE_HOURS}시간 지난 영상: {label}")
                continue

            reason = youtube_skip_reason(item)
            if reason:
                counts["rule"] += 1
                log.append(f"- {reason}: {label}")
                continue

        normalized_title = normalize(item["title"])
        is_direct = kind == "youtube" and bool(DIRECT_PATTERN.search(item["title"]))

        match_score, match_title = max(
            (
                (similar(normalized_title, previous_normalized), original_title)
                for previous_normalized, original_title in sent_titles
            ),
            default=(0, ""),
        )

        if match_score >= SIMILARITY:
            counts["title_dup"] += 1
            log.append(
                f"- 🔁 제목 유사도 중복 {match_score:.0%}: {label} ← {match_title}"
            )
            continue

        # 다이렉트 본편은 중요도 판단 없이 중복만 확인
        verdict, ai_match = ai_check(
            item["title"], sent_titles, "direct" if is_direct else kind,
            item.get("description", ""),
        )

        if verdict == "error":
            if item_id in seen:
                seen.remove(item_id)
            counts["held"] += 1
            log.append(f"- ⚠️ AI 검사 실패로 발송 보류: {label}")
            continue

        if verdict == "dup":
            counts["ai_dup"] += 1
            log.append(f"- 🤖 AI 중복: {label} ← {ai_match}")
            continue

        if verdict == "low":
            counts["low"] += 1
            log.append(f"- 💤 중요도 낮음: {label}")
            continue

        if send(item):
            time.sleep(1.5)
            sent_count += 1
            sent_titles.append((normalized_title, item["title"]))
            seen.append(f"T:{now.isoformat()}|{normalized_title}|{item['title']}")
            save_seen(seen)  # 중간에 멈춰도 다시 보내지 않도록 바로 저장
            mark = "📢 공식 전송" if kind == "official" else "▶️ 유튜브 전송"
            log.append(f"- {mark}: {label}" + partial_note(item))
        else:
            if item_id in seen:
                seen.remove(item_id)
            counts["held"] += 1
            log.append(f"- ⚠️ 모든 채널 전송 실패로 보류: {label}")

    save_seen(seen)

    names = [
        ("🔁 제목 유사 중복", "title_dup"),
        ("🤖 AI 중복", "ai_dup"),
        ("💤 중요도 낮음", "low"),
        ("📺 규칙 제외", "rule"),
        ("⏰ 시간 초과", "old"),
        ("⚠️ 보류", "held"),
    ]
    detail = " · ".join(f"{name} {counts[key]}" for name, key in names if counts[key])
    print(f"새 소식 {len(new_items)}개 중 {sent_count}개 전송 ({detail or '제외 없음'})")

    if log:
        headline = f"**{log_time}** · 새 소식 {len(new_items)}개 중 **{sent_count}개 전송**"
        if detail:
            headline += f" · {detail}"
        write_log(log_date, [headline, ""] + log)


if __name__ == "__main__":
    main()
