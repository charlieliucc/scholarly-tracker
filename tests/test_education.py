import base64
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.email_source import public_link, MailMessage, parse_message, parse_messages
from scripts.update import build


def mail(sender, body, subject="Daily"):
    return MailMessage("test", "INBOX", datetime(2026, 12, 12, tzinfo=timezone.utc),
                       sender, subject, body, "")


class EducationTests(unittest.TestCase):
    def test_oxford(self):
        message = mail("oxfordacademicalerts@oup.com", """
        <a href="https://click.skem1.com/click/private">View issue</a>
        <p>Articles</p><a href="https://click.skem1.com/click/private">Hype and the manufacture of impact in REF submissions</a>
        <p>Ken Hyland and Feng (Kevin) Jiang</p><p>Forum</p>
        <a href="https://academic.oup.com/applij/article/47/4/123/456?tracking=private">Institutional linguistic justice</a>
        <p>Ian Cushing and others</p><a href="https://click.skem1.com/click/private">Unsubscribe</a>
        """, "New issue: Applied Linguistics, Volume 47, Issue 4, August 2026")
        papers, result = parse_message(message)
        self.assertEqual(result, "ok")
        self.assertEqual([x["authors_text"] for x in papers], ["Ken Hyland and Feng (Kevin) Jiang", "Ian Cushing and others"])
        self.assertEqual([papers[0][k] for k in ("journal", "volume", "issue")], ["Applied Linguistics", "47", "4"])
        self.assertEqual(papers[0]["url"], "https://click.skem1.com/click/private")
        self.assertTrue(papers[1]["url"].endswith("?tracking=private"))
        self.assertFalse(papers[1]["search_link"])

    def test_email_link_policy(self):
        payload = b'{"Contact.Email":"reader@example.org"}'
        token = base64.b32encode(payload).decode().lower().replace("=", "%3D")
        for value in ("reader@example.org", "reader%2540example.org", token,
                      base64.urlsafe_b64encode(payload).decode().rstrip("=")):
            link, search = public_link("https://click.skem1.com/click/" + value, "academic.oup.com", "Test title")
            self.assertTrue(search)
            self.assertNotIn(value, link)
        message = mail("oxfordacademicalerts@oup.com",
                       f'<p>Articles</p><a href="https://click.skem1.com/click/{token}">Sample title</a><p>A. Reader</p>',
                       "New issue: Applied Linguistics, Volume 47, Issue 4, August 2026")
        papers, _ = parse_message(message)
        self.assertTrue(papers[0]["search_link"])
        self.assertNotIn(token, json.dumps(papers))
        original = "http://links.example.org/track?uid=123&src=THE%2Bdaily#section"
        self.assertEqual(public_link(original, "example.org", "Headline"), (original, False))

    def test_hechinger_proof_points(self):
        sender = "newsletter@hechingerreport.org"
        url = "https://hechingerreport.bluelena.io/ltlc/v1/sample?st=123"
        body = f"""
        <p>Proof Points</p><a href="https://example.org/view">View in browser</a>
        <h2>AI for teachers, conflicting results</h2><a href="{url}">Read the column</a>
        <h2>Key points</h2><a href="{url}">story</a>
        <a href="https://example.org/ad">new research</a><a href="https://example.org/event">Register now</a>
        <h2>Lit review</h2><h2 style="display:none"><br></h2>
        <p>Authors, “<a href="{url}a"><u>First study title</u></a>”</p>
        <p><a href="{url}b">Second study title</a><a href="{url}c">Second study title</a></p>
        <a href="{url}d">Become a sponsor</a><a href="{url}e">Share your thoughts</a>"""
        papers, stats = parse_messages([mail(sender, body), mail(sender + ".invalid", body),
                                        mail(sender, "<h2>Other newsletter</h2>")])
        self.assertEqual(papers, [])
        self.assertEqual(stats["unrecognized"], 1)
        self.assertEqual(stats["education_messages"], 2)
        self.assertEqual([(v["section"], v["title"], v["url"]) for v in stats["education"]], [
            ("Proof Points", "AI for teachers, conflicting results", url),
            ("Lit review", "First study title", url + "a"),
            ("Lit review", "Second study title", url + "b"),
        ])
        self.assertTrue(all(v["source"] == "Hechinger" for v in stats["education"]))

    def test_hechinger_text_only(self):
        msg = MailMessage("test", "INBOX", datetime.now(timezone.utc),
                          "newsletter@hechingerreport.org", "A column title", "", """
**Proof Points**
Read the column https://example.org/main
****Lit review****
Authors “**Study title** https://example.org/research
Become a sponsor https://example.org/ad
**Subscription settings** https://example.org/settings""")
        _, stats = parse_messages([msg])
        self.assertEqual([v["title"] for v in stats["education"]], ["A column title", "Study title"])

    def test_the(self):
        msg = mail("newsletters@timeshighereducationnewsletters.com", """
        <p>Good morning.</p><h1>Today’s essential reads</h1>
        <p>1. Students are <a href="https://links.timeshighereducationnewsletters.com/private">undertaking paid work</a> alongside their studies</p>
        <p>2.</p><p>Innovation needs <a href="https://www.timeshighereducation.com/news/example?private">clearer priorities</a></p>
        <h1>In focus: Africa</h1><p>3. Advertisement</p>""")
        articles, stats = parse_messages([msg])
        self.assertEqual(articles, [])
        self.assertEqual([x["title"] for x in stats["education"]],
                         ["Students are undertaking paid work alongside their studies", "Innovation needs clearer priorities"])
        self.assertEqual(stats["education"][0]["url"], "https://links.timeshighereducationnewsletters.com/private")
        self.assertTrue(stats["education"][1]["url"].endswith("?private"))
        self.assertFalse(stats["education"][1]["search_link"])

    def test_the_sections_without_essential_reads(self):
        msg = mail("newsletters@timeshighereducationnewsletters.com", """
        <h1>In focus: Where does AI leave peer review?</h1>
        <p>As <a href="https://example.org/focus">the use of AI</a> grows</p>
        <h2><a href="https://example.org/ad">Conference promotion</a></h2>
        <h1>Opinion</h1><h2>Author: A teaching strategy</h2>
        <p><a href="https://example.org/opinion">an excerpt</a></p>
        <h1>Global higher education new&#x73;</h1>
        <h2><a href="https://example.org/news">New university leadership</a></h2>
        <a href="https://example.org/index">Latest news</a>
        <h3>Practical insights for academics and university staff</h3>
        <h4>Using AI-guided enquiry</h4><p><a href="https://example.org/guide">guide</a></p>
        <h4>Four ways to make co-teaching work</h4><a href="https://example.org/team">team</a>
        <h3>More events</h3><h4><a href="https://example.org/event">Another event</a></h4>""")
        papers, stats = parse_messages([msg])
        self.assertFalse(papers)
        entries = stats["education"]
        practical = "Practical insights for academics and university staff"
        self.assertEqual([x["section"] for x in entries],
                         ["In focus", "Opinion", "Global higher education news", practical, practical])
        self.assertEqual([x["url"].split("/")[-1] for x in entries], ["focus", "opinion", "news", "guide", "team"])
        self.assertEqual(entries[0]["title"], "Where does AI leave peer review?")
        self.assertEqual(entries[1]["title"], "Author: A teaching strategy")

    def test_world_bank_and_unrelated_messages(self):
        body = '<a href="https://www.worldbank.org/en/news/example">School funding and education</a>'
        _, stats = parse_messages([
            mail("updates@worldbank.org", body, "Welcome!"),
            mail("updates@worldbank.org", body, "Research news"),
            mail("updates@worldbank.org.example.com", body),
            mail("newsletters@timeshighereducationnewsletters.com", "<h1>Opinion</h1>"),
        ])
        self.assertEqual([x["source"] for x in stats["education"]], ["World Bank"])
        self.assertEqual(stats["unrecognized"], 1)

    def test_build_and_retention(self):
        messages = [
            mail("EEI_pubs@rand.org", """<h2><a href="https://www.rand.org/pubs/research_briefs/example.html?private">Work-based learning in high school</a></h2>
            <a href="https://www.rand.org/pubs/research_briefs/example.html">FREE DOWNLOAD</a>
            <a href="https://www.rand.org/about.html">Get Updates from RAND</a>"""),
            mail("gemreport@gem-report.unesco.org", """<h2>Costing the expansion of pre-primary education</h2>
            <a href="https://click.gem-report.unesco.org/?private">Read more</a>
            <h2>Financing for equity in pre-primary education</h2><a href="https://click.gem-report.unesco.org/?private">Read more</a>"""),
        ]
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", GMAIL_USERNAME="test", GMAIL_APP_PASSWORD="test"), patch(
                "scripts.update.fetch_messages", return_value=(messages, {})):
            root = Path(tmp)
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"mail": {}, "metadata_fallback": {"enabled": False}, "doi_page": {"enabled": False}}))
            data = root / "education.json"
            data.write_text(json.dumps({"items": [{"date": "2026-12-05", "source": "THE", "title": "Expired"}]}))
            for _ in range(2):
                build(cfg, root, now=datetime(2026, 12, 13, tzinfo=timezone.utc))
            self.assertEqual([x["source"] for x in json.loads(data.read_text())["items"]], ["RAND", "UNESCO", "UNESCO"])
            self.assertTrue(all(x["url"].endswith("?private") for x in json.loads(data.read_text())["items"]))
            self.assertEqual(json.loads((root / "papers.json").read_text())["articles"], [])
