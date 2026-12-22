"""mtggoldfish listing & tournament page parsers.

Public functions:
  - get_tournaments(fmat, session): hit /tournaments/<fmat>, return the most
    recent ~10 tournament refs (link + format + deck_count).
  - get_tournament_page(link, session): hit /tournament/<id>, return the HTML.
    Pass it to the two parsers below as page_html to parse one download twice.
  - get_tournament_info(link, session): hit /tournament/<id>, return metadata
    (tournament_name / date / format / source_tour_id).
  - get_decks(link, session): hit /tournament/<id>, return list of deck refs
    (with win/loss or place); follows next page automatically.

Dependencies: requests + lxml + a caller-supplied requests.Session.
"""
import re
import time

import requests
from lxml import etree


class GoldfishPageFormatError(RuntimeError):
    """The page returned by mtggoldfish does not match the expected layout
    (404 / redesign / blocking / rate limit).
    """


DEFAULT_TIMEOUT = (10, 30)
NEXT_PAGE_SLEEP = 3.0

_VIEW_ALL_RE = re.compile(r"View All ([\d,]+) Decks")
_DECK_HREF_RE = re.compile(r"/deck/(\d+)")


def _listed_deck_count(heading, link: str) -> int | None:
    """Deck count the listing shows for the event under this <h4>.

    Larger events have a "View All N Decks" link after their preview table;
    small ones have no link and the table is complete, so count its decks.
    Returns None when unknown, which makes the caller visit the event page.
    """
    deck_ids: set[str] = set()
    for node in heading.itersiblings():
        if not isinstance(node.tag, str):  # comment
            continue
        if node.tag == "h4":  # next event
            break
        m = _VIEW_ALL_RE.search(" ".join(" ".join(node.itertext()).split()))
        if m:
            return int(m.group(1).replace(",", ""))
        for href in node.xpath("descendant-or-self::a/@href"):
            if href.split("#")[0] == link:
                # Links to the full event, but the text is not what we know:
                # the table is only a preview, so its size means nothing.
                return None
            deck = _DECK_HREF_RE.match(href)
            if deck:
                deck_ids.add(deck.group(1))
    return len(deck_ids) or None


def get_tournaments(fmat: str, session: requests.Session) -> list[dict]:
    """
    return:
        [
            {'link': '/tournament/63818', 'format': 'standard', 'deck_count': 32},
            {'link': '/tournament/63812', 'format': 'standard', 'deck_count': None},
            ...
        ]
    deck_count is None when the listing does not tell.
    """
    url = "https://www.mtggoldfish.com/tournaments/%s#paper" % fmat
    resp = session.get(url, timeout=DEFAULT_TIMEOUT)
    resp.close()
    if resp.status_code != 200:
        raise GoldfishPageFormatError(
            "unexpected status %s for /tournaments/%s" % (resp.status_code, fmat)
        )
    # Layout note: there is sometimes an extra <div class='tournaments-recent-events'>
    # wrapper between main/div and similar-events-container. Use a relative
    # contains() xpath so an extra layer or extra modifier class doesn't break.
    tournaments = etree.HTML(resp.text).xpath(
        "//div[contains(concat(' ', normalize-space(@class), ' '),"
        " ' similar-events-container ')]/h4"
    )
    result: list[dict] = []
    for tour in tournaments:
        link = tour.xpath("./a[1]/@href")[0]
        result.append(
            {
                "link": link,
                "format": fmat,
                "deck_count": _listed_deck_count(tour, link),
            }
        )
    return result


def get_tournament_page(link: str, session: requests.Session) -> str:
    """GET /tournament/<id>, return the HTML. Raises on any non-200."""
    resp = session.get(
        "https://www.mtggoldfish.com%s#paper" % link, timeout=DEFAULT_TIMEOUT
    )
    resp.close()
    if resp.status_code != 200:
        # mtggoldfish occasionally has gaps in the tournament id sequence
        # (deleted tournaments / Rails autoincrement rollback) -> 404.
        # Surface as a parse failure so the caller's GoldfishPageFormatError
        # except block can classify it as a soft skip rather than misleading
        # IndexError.
        raise GoldfishPageFormatError(
            "unexpected status %s for tournament %s" % (resp.status_code, link)
        )
    return resp.text


def get_tournament_info(
    link: str, session: requests.Session, page_html: str | None = None
) -> dict:
    """
    return:
        {
            'tournament_name': 'Standard League 2026-05-15',
            'date': '2026-05-15',
            'format': 'standard',
            'source_tour_id': '63818',
        }

    The format field is parsed from the 'Format: Standard' line in p[2]. The
    listing endpoint also exposes format, but the by-id enumeration entrypoint
    does not, so we always emit format here for a single source of truth.
    """
    if page_html is None:
        page_html = get_tournament_page(link, session)
    dom = etree.HTML(page_html)
    # The title used to be <h2>; seen as <h1> on 2026-12-22. Accept both.
    name_nodes = dom.xpath(
        "/html/body/main/div/*[self::h1 or self::h2]/text()"
    )
    if not name_nodes:
        raise GoldfishPageFormatError("missing title h1/h2 on %s" % link)
    tournament_name = name_nodes[0]
    p2_texts = dom.xpath("/html/body/main/div/p[2]/text()")
    if len(p2_texts) < 2:
        raise GoldfishPageFormatError("missing p[2] segments on %s" % link)
    # p2_texts is 4 segments:
    #   ['\nFormat: Standard\n', '\n Date: 2026-05-15\n', '\nSource:\n', '\n']
    tournament_date = p2_texts[1][8:-1]
    fmat_raw = p2_texts[0].strip()  # 'Format: Standard'
    if fmat_raw.lower().startswith("format:"):
        fmat = fmat_raw[len("format:"):].strip().lower()
    else:
        fmat = ""
    source_tour_id = link.split("/")[2]
    return {
        "tournament_name": tournament_name,
        "date": tournament_date,
        "format": fmat,
        "source_tour_id": source_tour_id,
    }


def get_decks(
    link: str, session: requests.Session, page_html: str | None = None
) -> list[dict]:
    """
    return:
        [{'link': '/deck/3453012', 'place': 1}, ...]               # PLACE mode
        [{'link': '/deck/3453309', 'win': 5, 'loss': 0}, ...]      # WIN-LOSS mode
    """
    text_body = page_html
    if text_body is None:
        text_body = get_tournament_page(link, session)
    deck_list = etree.HTML(text_body).xpath(
        '//table[@class="table-tournament"]/tr[not(contains(@style,"display: none;"))]'
    )
    if not deck_list:
        return []

    def _to_int(x: str) -> int:
        return int(x) if x else 0

    result: list[dict] = []
    for deck in deck_list:
        td1 = deck.xpath("./td[1]/text()")
        td2_href = deck.xpath("./td[2]/a/@href")
        if not td1 or not td2_href:
            continue
        record = td1[0][1:-1]
        deck_link = td2_href[0]
        # mtggoldfish occasionally puts a promo row at the top of the deck
        # table (e.g. "/deck/custom/standard") with a non-numeric trailing
        # segment. Filter to /deck/<digits> only.
        if not deck_link.startswith("/deck/") or not deck_link.split("/")[-1].isdigit():
            continue
        if "\xa0" in record or "-" in record:
            record = record.replace("\xa0", "")
            # win-loss mode
            parts = record.split("-")
            if len(parts) < 2:
                continue
            try:
                result.append(
                    {
                        "link": deck_link,
                        "win": _to_int(parts[0]),
                        "loss": _to_int(parts[1]),
                    }
                )
            except (ValueError, TypeError):
                continue
            continue
        # place mode
        try:
            result.append(
                {
                    "link": deck_link,
                    "place": int(td1[0][1:-1][:-2]),
                }
            )
        except (ValueError, TypeError):
            continue

    # if it has next page. Do not rely on rel="next": the site dropped it (seen
    # 2026-12-22). On the last page the <li> is marked "disabled".
    next_page_elems = etree.HTML(text_body).xpath(
        '//li[contains(@class, "next") and not(contains(@class, "disabled"))]'
        '/a[contains(@class, "page-link") and @href]'
    )
    if len(next_page_elems) > 0:
        next_page_link = next_page_elems[0].get("href")
        if next_page_link:
            time.sleep(NEXT_PAGE_SLEEP)
            result += get_decks(next_page_link, session)

    return result
