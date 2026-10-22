"""Regenerate the synthetic YC page fixture: `uv run python tests/fixtures/make_fixtures.py`.

Synthetic data only (Example Co, made-up founders). It mirrors the real page structure
(Inertia `data-page` JSON) and the URL shapes seen on live pages: www/no-www LinkedIn,
trailing slashes, X URLs with `/following` or `?s=11`, a founder without X, and an
inactive former founder.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

HERE = Path(__file__).parent

company = {
    "id": 1,
    "slug": "example-co",
    "name": "Example Co",
    "batch": "W27",
    "batch_name": "Winter 2027",
    "one_liner": "The workspace that does the work for example teams",
    "website": "https://example.com/",
    "long_description": "Example Co builds apps and automations for operations teams.",
    "tags": ["B2B", "AI"],
    "ycdc_status": "Active",
    "year_founded": 2026,
    "team_size": 4,
    "linkedin_url": "https://www.linkedin.com/company/example-co",
    "twitter_url": "https://x.com/exampleco",
    "founders": [
        {"user_id": 1, "is_active": True, "full_name": "Ada Example", "title": "Founder/CEO",
         "founder_bio": "Synthetic.", "twitter_url": None,
         "linkedin_url": "https://www.linkedin.com/in/ada-example/", "has_email": True},
        {"user_id": 2, "is_active": True, "full_name": "Bo Example", "title": "Founder/COO",
         "founder_bio": "Synthetic.", "twitter_url": "",
         "linkedin_url": "https://www.linkedin.com/in/bo-example/", "has_email": True},
        {"user_id": 3, "is_active": True, "full_name": "Cy O'Example",
         "title": "Founder/COO + President", "founder_bio": "Synthetic.",
         "twitter_url": "https://x.com/cy_example/following",
         "linkedin_url": "https://linkedin.com/in/cy-oexample", "has_email": True},
        {"user_id": 4, "is_active": True, "full_name": "Di Example", "title": "Founder/CTO",
         "founder_bio": "Synthetic.", "twitter_url": "https://x.com/DiExample?s=11",
         "linkedin_url": "https://www.linkedin.com/in/di-example/", "has_email": True},
        {"user_id": 5, "is_active": False, "full_name": "Ex Example", "title": "Former Founder",
         "founder_bio": "", "twitter_url": None, "linkedin_url": None, "has_email": False},
    ],
}  # fmt: skip

page = {
    "component": "CompanyProfilePage",
    "props": {"company": company, "newsItems": [], "launches": [], "signedIn": False},
    "url": "/companies/example-co",
    "version": "synthetic",
}

attr = html.escape(json.dumps(page), quote=True)
doc = f"""<!DOCTYPE html>
<html><head><title>Example Co: The workspace | Y Combinator</title></head>
<body>
<div id="CompanyProfilePage-react-component" data-page="{attr}"></div>
<h3>Active Founders</h3>
</body></html>
"""

if __name__ == "__main__":
    (HERE / "yc_page_example.html").write_text(doc, encoding="utf-8")
    print("wrote yc_page_example.html")  # noqa: T201
