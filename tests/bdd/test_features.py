"""Auto-generate one pytest test per scenario under ``features/``.

Every ``Scenario`` in every ``.feature`` file becomes a pytest test via
``pytest_bdd.scenarios``. Tests whose steps are not yet implemented fail
with ``StepDefinitionNotFoundError`` — the intended signal to drive
implementation from the spec.
"""

from __future__ import annotations

from pathlib import Path

from pytest_bdd import given, scenarios, then, when

scenarios(str(Path(__file__).resolve().parents[2] / "features"))


@given("I am on the Workdash homepage", target_fixture="website_homepage")
def website_homepage():
    site = Path(__file__).resolve().parents[2] / "site"
    return site, (site / "index.html").read_text()


@when("I follow the link to Why Workdash", target_fixture="website_article")
def website_article(website_homepage):
    site, homepage = website_homepage
    filename = "news-2026-12-09-why-workdash.html"
    assert f'href="{filename}"' in homepage
    return (site / filename).read_text()


@then("I can read about the work-centric workflow and its limits")
def article_explains_workflow(website_article):
    assert "The work is the thing worth organizing" in website_article
    assert "not security sandboxes" in website_article


@then("I can play the embedded demonstration directly or open it on YouTube")
def article_has_demo(website_article):
    assert 'src="https://www.youtube-nocookie.com/embed/rKMsjjO_gmg"' in website_article
    assert 'href="https://www.youtube.com/watch?v=rKMsjjO_gmg"' in website_article
