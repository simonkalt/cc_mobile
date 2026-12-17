"""Generic pages often put a short blurb in og:description and the posting in the body."""

import json
import unittest

from job_url_analyzer import JobExtractionResult, extract_from_html

BRAINTRUST_URL = "https://app.usebraintrust.com/jobs/19281"

PAGE_HTML = """
<html><head>
<meta property="og:title" content="Senior Full-Stack Engineer (On-site, Las Vegas) - Relocatio…"/>
<meta property="og:description" content="Explore Senior Full-Stack Engineer (On-site, Las Vegas) - Relocation available at Bold X Talent on Braintrust."/>
<meta name="description" content="Explore Senior Full-Stack Engineer (On-site, Las Vegas) - Relocation available at Bold X Talent on Braintrust."/>
</head><body>
<span class="inline-flex">
  <a data-company-link="" href="/employers/9840?job=19281">Bold X Talent</a>
</span>
<h1>Senior Full-Stack Engineer (On-site, Las Vegas) - Relocation available</h1>
<h2>Job description</h2>
<div>
  <p>About the company</p>
  <p>A profitable, venture-backed online collectibles platform. Customers buy digital packs filled with real trading cards, then choose to have their cards shipped, stored in a secure vault, listed on the marketplace, or sold back. The role owns wallet balances, deposits, withdrawals, and the ledger.</p>
</div>
</body></html>
"""

JSON_LD_LIST_HTML = """
<html><head>
<script type="application/ld+json">
%s
</script>
</head><body></body></html>
"""


LEVER_URL = (
    "https://jobs.lever.co/pditechnologies/bd15e7ac-b110-4f8d-b4bd-5152b031f504"
)

LEVER_HTML = """
<html><head>
<script type="application/ld+json">
%s
</script>
<meta property="og:description" content="We are looking for an AI-First Senior Director of Engineering."/>
</head><body>
<h2>Senior Director of Engineering, Security Solutions (AI-First)</h2>
</body></html>
"""


class GenericJobExtractTests(unittest.TestCase):
    def test_prefers_company_link_h1_and_job_description_section(self):
        result = extract_from_html(PAGE_HTML, BRAINTRUST_URL)

        self.assertEqual(result.company, "Bold X Talent")
        self.assertEqual(
            result.job_title,
            "Senior Full-Stack Engineer (On-site, Las Vegas) - Relocation available",
        )
        self.assertIn("venture-backed online collectibles", result.job_description)
        self.assertNotIn("Explore Senior Full-Stack", result.job_description)
        self.assertGreater(len(result.job_description), 300)
        self.assertTrue(result.has_minimum_data())
        self.assertTrue(result.is_complete)

    def test_reads_job_posting_from_json_ld_array(self):
        payload = [
            {"@type": "Organization", "name": "Ignore"},
            {
                "@type": "JobPosting",
                "title": "Staff Engineer",
                "description": "<p>" + ("Build the ledger. " * 20) + "</p>",
                "hiringOrganization": {"@type": "Organization", "name": "Northwind"},
            },
        ]
        html = JSON_LD_LIST_HTML % json.dumps(payload)
        result = extract_from_html(html, "https://jobs.example.com/openings/9")

        self.assertEqual(result.company, "Northwind")
        self.assertEqual(result.job_title, "Staff Engineer")
        self.assertIn("Build the ledger.", result.job_description)
        self.assertTrue(result.has_minimum_data())

    def test_json_ld_description_keeps_siblings_after_the_opening_paragraph(self):
        about = (
            "At PDI Technologies, we empower some of the world's leading brands. "
            "This opening paragraph is only the company introduction."
        )
        description = (
            f"<p>{about}</p><p><br></p><p></p>"
            "<p>We are looking for an AI-First Senior Director of Engineering "
            "to lead the engineering organization.</p>"
            "<b>What You'll Do</b><div><h3>Lead the AI-first shift</h3>"
            "<ul><li>Redesign how teams plan, build, and release software.</li></ul></div>"
        )
        payload = {
            "@context": "http://schema.org",
            "@type": "JobPosting",
            "title": "Senior Director of Engineering, Security Solutions (AI-First)",
            "description": description,
            "hiringOrganization": {"@type": "Organization", "name": "PDI Technologies"},
        }
        result = extract_from_html(LEVER_HTML % json.dumps(payload), LEVER_URL)

        self.assertEqual(result.company, "PDI Technologies")
        self.assertIn("company introduction", result.job_description)
        self.assertIn("AI-First Senior Director of Engineering", result.job_description)
        self.assertIn("What You'll Do", result.job_description)
        self.assertIn("Redesign how teams plan", result.job_description)
        self.assertGreater(len(result.job_description), len(about) + 80)

    def test_llm_merge_replaces_missing_company_and_short_description(self):
        from job_url_analyzer import _field_unspecified, _prefer_longer_description

        current = JobExtractionResult()
        current.company = None
        current.job_description = "Explore this role at Bold X Talent on Braintrust."
        longer = "A profitable, venture-backed platform. " * 12

        self.assertTrue(_field_unspecified(current.company))
        self.assertFalse(_field_unspecified("Bold X Talent"))
        merged = _prefer_longer_description(current.job_description, longer)
        self.assertEqual(merged, longer)
        self.assertGreater(len(merged), len(current.job_description) + 200)


if __name__ == "__main__":
    unittest.main()
