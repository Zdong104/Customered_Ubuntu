"""Shared helpers: formatting, meeting-link parsing, description cleanup, state, logging."""
import datetime as dt
import html
import json
import os
import re
import sys

from gi.repository import GLib, Gio

APP_ID = 'io.github.zdong104.RemindersPlus'
STATE_FILE = os.path.join(GLib.get_user_config_dir(), 'reminders-plus', 'state.json')

LOG_FILE = None


def log(msg):
    line = f'{dt.datetime.now():%Y-%m-%d %H:%M:%S} reminders-plus: {msg}'
    try:
        if LOG_FILE:
            with open(LOG_FILE, 'a') as f:
                f.write(line + '\n')
        else:
            print(line, file=sys.stderr, flush=True)
    except OSError:
        pass


def use_24h():
    try:
        return Gio.Settings.new('org.gnome.desktop.interface').get_string('clock-format') != '12h'
    except Exception:
        return True


H24 = use_24h()


def fmt_clock(d):
    if H24:
        return d.strftime('%H:%M')
    return d.strftime('%I:%M %p').lstrip('0').lower()


def fmt_day(d, today=None, year=False):
    today = today or dt.date.today()
    day = d.date() if isinstance(d, dt.datetime) else d
    delta = (day - today).days
    if delta == 0:
        return 'Today'
    if delta == 1:
        return 'Tomorrow'
    if delta == -1:
        return 'Yesterday'
    s = f'{day.strftime("%a")} {day.day} {day.strftime("%b")}'
    if year or day.year != today.year:
        s += f' {day.year}'
    return s


def fmt_duration(seconds):
    m = int(round(seconds / 60))
    if m < 60:
        return f'{m} min'
    h, mm = divmod(m, 60)
    if h < 24:
        return f'{h} h {mm} min' if mm else (f'{h} hour' if h == 1 else f'{h} hours')
    d, hh = divmod(h, 24)
    if hh == 0 and mm == 0:
        return '1 day' if d == 1 else f'{d} days'
    return f'{d} d {hh} h'


def fmt_minutes(m):
    if m < 60:
        return f'{m} minutes' if m != 1 else '1 minute'
    if m % 1440 == 0:
        d = m // 1440
        return '1 day' if d == 1 else f'{d} days'
    if m % 60 == 0:
        h = m // 60
        return '1 hour' if h == 1 else f'{h} hours'
    return f'{m // 60} h {m % 60} min'


def fmt_minutes_short(m):
    if m < 60:
        return f'{m} min'
    if m % 1440 == 0:
        return f'{m // 1440} day' + ('s' if m // 1440 > 1 else '')
    if m % 60 == 0:
        return f'{m // 60} h'
    return f'{m // 60} h {m % 60} min'


def rel_amount(seconds):
    s = abs(seconds)
    if s < 90:
        return '1 min'
    if s < 3600:
        return f'{int(round(s / 60))} min'
    if s < 86400:
        h = int(round(s / 3600))
        return f'{h} hour' + ('s' if h > 1 else '')
    d = int(s // 86400)
    return f'{d} day' + ('s' if d > 1 else '')


def local_tz_name():
    try:
        link = os.readlink('/etc/localtime')
        if 'zoneinfo/' in link:
            return link.split('zoneinfo/', 1)[1]
    except OSError:
        pass
    try:
        with open('/etc/timezone') as f:
            return f.read().strip()
    except OSError:
        return None


# --------------------------------------------------------------------------- meeting links / description

MEETING_PATTERNS = [
    ('Google Meet', re.compile(r'https://meet\.google\.com/[a-z]{3,4}-[a-z]{4}-[a-z]{3,4}(?:\?[^\s<>"\']*)?', re.I)),
    ('Zoom', re.compile(r'https://(?:[\w-]+\.)?zoom(?:gov)?\.(?:us|com)/(?:j|my|w|wc/join)/[^\s<>"\']+', re.I)),
    ('Microsoft Teams', re.compile(r'https://teams\.(?:microsoft|live)\.com/(?:l/meetup-join|meet)/[^\s<>"\']+', re.I)),
    ('Webex', re.compile(r'https://[\w-]+\.webex\.com/[^\s<>"\']+', re.I)),
]

GOOGLE_DELIM = re.compile(r'^\s*-::~[:~]+::-\s*$', re.M)
TEAMS_RULE = re.compile(r'^\s*_{20,}\s*$', re.M)
ZOOM_BLOCK = re.compile(
    r'^[^\n]*(?:is inviting you to a scheduled Zoom meeting|Join Zoom Meeting)[^\n]*$.*?'
    r'(?:^\s*Find your local number[^\n]*$|\Z)', re.S | re.M | re.I)
BOILER_LINE = re.compile(
    r'^\s*(?:Join with Google Meet|Join by phone|Or dial:|More phone numbers|Learn more about Meet|'
    r'Please do not edit this section|Join Zoom Meeting|Meeting ID:|Passcode:|One tap mobile|'
    r'Dial by your location|Find your local number|Microsoft Teams meeting|Join on your computer|'
    r'Click here to join the meeting|Join the meeting now|Download Teams|For organizers:|'
    r'Learn More\s*\|\s*Meeting options|Invitation from Google Calendar|You are receiving this email|'
    r'Forwarding this invitation could allow)', re.I)
DIAL_RE = re.compile(r'Or dial:\s*(?:\((?P<cc>[A-Z]{2})\)\s*)?(?P<num>\+?[\d][\d\s().-]{5,}\d)\s*(?:PIN:\s*(?P<pin>[\d#]+))?', re.I)
URL_RE = re.compile(r'(?:https?://|mailto:|www\.)[^\s<>"\']+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+', re.I)


def unfold_ics(s):
    return s.replace('\r\n ', '').replace('\n ', '').replace('\r\n\t', '').replace('\n\t', '')


def find_meeting(*texts):
    for name, rx in MEETING_PATTERNS:
        for t in texts:
            if not t:
                continue
            m = rx.search(t)
            if m:
                url = m.group(0).rstrip('.,;:)]>\'"')
                return name, url
    return None, None


def looks_html(s):
    return bool(re.search(r'<(?:br|p|a|b|i|u|span|div|ul|ol|li|html|strong|em)\b[^>]*>', s, re.I))


def html_to_text(s):
    def link(m):
        url = m.group(1)
        inner = html.unescape(re.sub(r'<[^>]+>', '', m.group(2))).strip()
        if not inner or inner == url or inner.rstrip('/') == url.rstrip('/'):
            return url
        return f'{inner} ({url})'
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'(?i)</(?:p|div|li|tr|h\d)>', '\n', s)
    s = re.sub(r'(?i)<li[^>]*>', '• ', s)
    s = re.sub(r'(?is)<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', link, s)
    s = re.sub(r'<[^>]+>', '', s)
    return html.unescape(s)


def clean_description(text, meeting_url=None):
    if not text:
        return ''
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if looks_html(text):
        text = html_to_text(text)
    # Google Calendar conference block
    ms = list(GOOGLE_DELIM.finditer(text))
    if len(ms) >= 2:
        text = text[:ms[0].start()] + text[ms[-1].end():]
    elif len(ms) == 1:
        text = text[:ms[0].start()]
    # Microsoft Teams block (between ____ rules)
    rules = list(TEAMS_RULE.finditer(text))
    if len(rules) >= 2:
        text = text[:rules[0].start()] + text[rules[-1].end():]
    elif len(rules) == 1 and re.search(r'teams', text[rules[0].end():], re.I):
        text = text[:rules[0].start()]
    text = ZOOM_BLOCK.sub('', text)
    out = []
    for line in text.split('\n'):
        if BOILER_LINE.search(line):
            continue
        if meeting_url and line.strip().strip('<>') == meeting_url:
            continue
        out.append(line.rstrip())
    text = '\n'.join(out)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def short_url(url, limit=46):
    disp = re.sub(r'^(?:https?://|mailto:)', '', url)
    if disp.endswith('/'):
        disp = disp[:-1]
    if len(disp) > limit:
        disp = disp[:limit - 1] + '…'
    return disp


def linkify(text):
    out, pos = [], 0
    esc = GLib.markup_escape_text
    for m in URL_RE.finditer(text):
        url = m.group(0)
        trail = ''
        while url and url[-1] in '.,;:!?]}>\'"' or (url.endswith(')') and url.count('(') < url.count(')')):
            trail = url[-1] + trail
            url = url[:-1]
        if not url:
            continue
        out.append(esc(text[pos:m.start()]))
        low = url.lower()
        if low.startswith(('http://', 'https://', 'mailto:')):
            href = url
        elif low.startswith('www.'):
            href = 'https://' + url
        else:
            href = 'mailto:' + url
        out.append(f'<a href="{esc(href)}">{esc(short_url(url) if "://" in url else url)}</a>{esc(trail)}')
        pos = m.end()
    out.append(esc(text[pos:]))
    return ''.join(out)




# --------------------------------------------------------------------------- description split (editor)

def split_description(text):
    """Split a raw DESCRIPTION into (user_text, conference_block) so the editor can show/edit only the
    user's part and re-append the auto-generated Meet/Teams/Zoom block untouched on save."""
    if not text:
        return '', ''
    t = text.replace('\r\n', '\n')
    ms = list(GOOGLE_DELIM.finditer(t))
    if len(ms) >= 2:
        return (t[:ms[0].start()] + t[ms[-1].end():]).strip(), t[ms[0].start():ms[-1].end()]
    rules = list(TEAMS_RULE.finditer(t))
    if len(rules) >= 2:
        return (t[:rules[0].start()] + t[rules[-1].end():]).strip(), t[rules[0].start():rules[-1].end()]
    m = ZOOM_BLOCK.search(t)
    if m:
        return (t[:m.start()] + t[m.end():]).strip(), m.group(0)
    return t.strip(), ''


def join_description(user_text, block):
    user_text = (user_text or '').strip()
    if block:
        return (user_text + '\n\n' + block) if user_text else block
    return user_text


# --------------------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


STATE_READONLY = False


def save_state(update):
    if STATE_READONLY:
        return
    st = load_state()
    st.update(update)
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def ellip(s, n):
    return s if len(s) <= n else s[:n - 1] + '…'


def day_start(d):
    if isinstance(d, dt.datetime):
        d = d.date()
    return dt.datetime(d.year, d.month, d.day)


def week_start(d, first_weekday=6):
    """first_weekday: 0=Monday ... 6=Sunday (US default)."""
    d = d.date() if isinstance(d, dt.datetime) else d
    return d - dt.timedelta(days=(d.weekday() - first_weekday) % 7)


def first_weekday():
    """0=Monday..6=Sunday, from the locale (LC_TIME first_weekday) with US fallback."""
    try:
        import subprocess
        out = subprocess.run(['locale', 'first_weekday', 'week-1stday'], capture_output=True, text=True,
                             timeout=2).stdout.split()
        fw, base = int(out[0]), out[1]
        # week-1stday 19971130 = Sunday; first_weekday 1 => that day, 2 => next day
        base_wd = dt.date(int(base[:4]), int(base[4:6]), int(base[6:8])).weekday()
        return (base_wd + fw - 1) % 7
    except Exception:
        return 6


def fmt_hour(h):
    if H24:
        return f'{h:02d}:00'
    if h == 0:
        return '12 AM'
    if h == 12:
        return 'Noon'
    return f'{h % 12} {"AM" if h < 12 else "PM"}'


def parse_rgba(color):
    from gi.repository import Gdk
    c = Gdk.RGBA()
    if color and c.parse(color):
        return (c.red, c.green, c.blue)
    return (0.55, 0.6, 0.68)


MEET_BOILERPLATE = (  # demo data only (--demo / --screenshot); made-up link and numbers
    '-::~:~::~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~::~:~::-\n'
    'Join with Google Meet: https://meet.google.com/abc-defg-hij\n'
    'Or dial: (US) +1 555-0100 PIN: 123456789#\n'
    'More phone numbers: https://tel.meet/abc-defg-hij?pin=1234567890123&hs=7\n\n'
    'Learn more about Meet at: https://support.google.com/a/users/answer/9282720\n\n'
    'Please do not edit this section.\n'
    '-::~:~::~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~::~:~::-')
