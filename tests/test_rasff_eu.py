import httpx
import pytest

from app.modules.recalls import rasff_eu, service
from app.modules.recalls.classifier import classify
from app.modules.recalls.rasff_eu import (
    RASFF_WINDOW_HOST,
    RasffRecord,
    enrich_records,
    fetch_rasff,
    is_recall,
    normalize_rasff,
)
from app.modules.recalls.schemas import RecallCategory, RecallStats

# Trimmed verbatim from the official DG SANTE data-lake API (irasff-general-info-view, v1.1). An
# alert whose distribution list mixes EU members with non-European territories (Cayman Islands,
# Congo, Marshall Islands, Saint Martin) that have no ISO mapping — they must be dropped, not error.
ALERT = {
    "NOTIF_ID": 856736,
    "NOTIFICATION_REFERENCE": "2026.5974",
    "NOTIF_DATE": "2026-07-06T00:00:00",
    "NOTIFICATION_STATUS_DESC": "ec_validated",
    "PRODUCT_NAME": "Saint Marcellin IGP",
    "PRODUCT_CATEGORY_DESC": "milk and milk products",
    "NOTIFICATION_TYPE_DESC": "food",
    "NOTIF_SUBJECT": "DLC issue on cheese labelling ",
    "NOTIFYNG_COUNTRY_DESC": "France",
    "NOTIFICATION_CLASSIFICAT_DESC": "alert notification",
    "NOTIFICATION_BASIS_DESC": "company's own check",
    "RISK_DECISION_DESC": "potentially serious",
    "HAZARD_CATEGORY_NAME": None,
    "ORIGIN_COUNTRY_DESC": "France",
    "DISTRIBUTION_COUNTRY_DESC": (
        "Belgium *** Cayman Islands *** Congo *** Germany *** Italy *** Malta *** "
        "Marshall Islands *** Monaco *** Netherlands *** Poland *** Saint Martin"
    ),
    "DISTRIBUTION_STATUS_DESC": "distribution to other member countries",
    "NETWORK_DESC": "RASFF",
}

# A real border-rejection row — product stopped at the frontier, no distribution. Must be filtered
# out as a non-recall. Its subject has a leading tab and its hazard has the feed's doubled spaces.
BORDER = {
    "NOTIF_ID": 856678,
    "NOTIFICATION_REFERENCE": "2026.6001",
    "NOTIF_DATE": "2026-07-07T00:00:00",
    "NOTIFICATION_STATUS_DESC": "ec_validated",
    "PRODUCT_NAME": "Aves",
    "PRODUCT_CATEGORY_DESC": "poultry meat and poultry meat products",
    "NOTIFICATION_TYPE_DESC": "food",
    "NOTIF_SUBJECT": "\tSalmonella spp. in poultry meat preparation from Brazil.",
    "NOTIFYNG_COUNTRY_DESC": "Netherlands",
    "NOTIFICATION_CLASSIFICAT_DESC": "border rejection notification",
    "NOTIFICATION_BASIS_DESC": "border control - consignment detained",
    "RISK_DECISION_DESC": "serious",
    "HAZARD_CATEGORY_NAME": "Salmonella spp.  - {pathogenic micro-organisms}",
    "ORIGIN_COUNTRY_DESC": "Brazil",
    "DISTRIBUTION_COUNTRY_DESC": None,
    "DISTRIBUTION_STATUS_DESC": "no distribution from notifying country",
    "NETWORK_DESC": "RASFF",
}

# A real RASFF Window detail payload (notification 2026.6073) — a French recall whose national link
# lives on the "recall from consumer" measure, not the "withdrawal from the market" one.
DETAIL = {
    "product": {
        "measures": [
            {
                "takenBy": {"organizationName": "France", "isoCode": "FR"},
                "actionTaken": {"description": "withdrawal from the market"},
            },
            {
                "takenBy": {"organizationName": "France", "isoCode": "FR"},
                "url": "rappel.conso.gouv.fr/fiche-rappel/22514/Interne",
                "actionTaken": {"description": "recall from consumer"},
            },
        ]
    }
}


@pytest.fixture(autouse=True)
def _stub_classifier(monkeypatch):
    # Isolate normalization from the ML classifier, like every other feed's tests.
    monkeypatch.setattr(rasff_eu, "classify", lambda _text: (RecallCategory.other, 0.5))


def _normalize(raw):
    return normalize_rasff(RasffRecord.model_validate(raw))


def _mock_httpx(monkeypatch, handler):
    # Route every httpx.Client through a MockTransport. Capture the real class first — after the
    # patch, referencing httpx.Client inside the factory would resolve to the factory itself.
    real_client = httpx.Client

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)


def test_alert_maps_countries_to_iso_dropping_unknowns():
    row = _normalize(ALERT)
    assert row["source"] == "rasff"
    assert row["country"] == "eu"
    assert row["recall_number"] == "2026.5974"
    assert row["notifying_country"] == "FR"
    assert row["origin_countries"] == ["FR"]
    # EU members + Monaco kept in feed order; the four non-European territories with no ISO mapping
    # are dropped rather than raising.
    assert row["distribution_countries"] == ["BE", "DE", "IT", "MT", "MC", "NL", "PL"]
    assert row["company_name"] is None
    assert row["classification"] is None  # RASFF has no native class ladder
    assert row["state"] is None and row["states"] is None


# Verbatim from the v1.2 API, which renamed HAZARD_CATEGORY_NAME to FINDING_NAME_CATEGORY.
BORDER_V1_2 = {
    "NOTIF_ID": 895681,
    "NOTIFICATION_REFERENCE": "2026.11579",
    "NOTIF_DATE": "2026-12-23T00:00:00",
    "NOTIFICATION_STATUS_DESC": "ec_validated",
    "PRODUCT_NAME": "Processed animal proteins (Ovis aries)",
    "PRODUCT_CATEGORY_DESC": "feed materials",
    "NOTIFICATION_TYPE_DESC": "feed",
    "NOTIF_SUBJECT": "Salmonella in processed animal proteins (Ovis aries) from Australia",
    "NOTIFYNG_COUNTRY_DESC": "Belgium",
    "NOTIFICATION_CLASSIFICAT_DESC": "border rejection notification",
    "NOTIFICATION_BASIS_DESC": "border control - consignment detained",
    "RISK_DECISION_DESC": "not serious",
    "FINDING_NAME_CATEGORY": "Salmonella   - {pathogenic micro-organisms}",
    "ORIGIN_COUNTRY_DESC": "Australia",
    "DISTRIBUTION_COUNTRY_DESC": None,
    "DISTRIBUTION_STATUS_DESC": "product not (yet) placed on the market",
    "NETWORK_DESC": "RASFF",
}


@pytest.mark.parametrize("raw", [BORDER, BORDER_V1_2])
def test_hazards_are_read_from_either_api_version_and_stored_under_one_key(raw):
    hazards = raw.get("HAZARD_CATEGORY_NAME") or raw["FINDING_NAME_CATEGORY"]
    record = RasffRecord.model_validate(raw)
    assert record.hazards == hazards
    # The re-derivation scripts read this key straight out of the stored JSON (scripts/_common.py).
    stored = normalize_rasff(record)["raw"]
    assert stored["HAZARD_CATEGORY_NAME"] == hazards
    assert "FINDING_NAME_CATEGORY" not in stored


def test_border_rejection_is_not_a_recall():
    assert is_recall(RasffRecord.model_validate(ALERT)) is True
    assert is_recall(RasffRecord.model_validate(BORDER)) is False


def test_empty_distribution_normalizes_to_none_not_empty_list():
    # A border-stopped product has no distribution; the field must be None (the states none_as_null
    # contract), so it reads as "no known distribution" rather than an empty array.
    row = _normalize(BORDER)
    assert row["distribution_countries"] is None
    assert row["origin_countries"] == ["BR"]


def test_hazard_and_subject_whitespace_is_collapsed():
    # The subject's leading tab and the hazard's doubled internal spaces must be flattened.
    row = _normalize(BORDER)
    assert row["reason_text"] == "Salmonella spp. in poultry meat preparation from Brazil."
    assert not row["reason_text"].startswith((" ", "\t"))


# Verbatim from the DG SANTE API: a French notifier's subject spells it "Salmonelle", while the
# structured hazard field stays canonical. It was categorized "other" despite its Salmonella chip.
SALMONELLE = {
    "NOTIF_ID": 878018,
    "NOTIFICATION_REFERENCE": "2026.8845",
    "NOTIF_DATE": "2026-10-06T00:00:00",
    "NOTIFICATION_STATUS_DESC": "ec_validated",
    "PRODUCT_NAME": "chicken-based product",
    "PRODUCT_CATEGORY_DESC": "poultry meat and poultry meat products",
    "NOTIFICATION_TYPE_DESC": "food",
    "NOTIF_SUBJECT": "Salmonelle detected in a chicken-based product",
    "NOTIFYNG_COUNTRY_DESC": "France",
    "NOTIFICATION_CLASSIFICAT_DESC": "alert notification",
    "NOTIFICATION_BASIS_DESC": "company's own check",
    "RISK_DECISION_DESC": "serious",
    "HAZARD_CATEGORY_NAME": "Salmonella   - {non-pathogenic micro-organisms}",
    "ORIGIN_COUNTRY_DESC": "Poland",
    "DISTRIBUTION_COUNTRY_DESC": "France",
    "DISTRIBUTION_STATUS_DESC": "distribution restricted to notifying country",
    "NETWORK_DESC": "RASFF",
}


@pytest.fixture
def _real_classifier(monkeypatch):
    # classify is the pure-Python labeler now (no model to isolate from), so these tests can undo
    # the autouse stub and exercise the real category decision.
    monkeypatch.setattr(rasff_eu, "classify", classify)


@pytest.mark.usefixtures("_real_classifier")
def test_foreign_spelled_subject_is_categorized_as_pathogen():
    row = _normalize(SALMONELLE)
    assert row["category"] == RecallCategory.pathogen.value
    assert {"type": "pathogen", "value": "Salmonella"} in row["entities"]


@pytest.mark.usefixtures("_real_classifier")
def test_category_reads_the_hazard_field_not_just_the_subject():
    # A subject naming no cause must still be categorized from the structured hazard names — the
    # same text the entity chips come from, so category and chips can't disagree.
    row = _normalize({**SALMONELLE, "NOTIF_SUBJECT": "Contamination of a chicken-based product"})
    assert row["category"] == RecallCategory.pathogen.value
    assert row["category_confidence"] == 1.0


def test_missing_reference_raises():
    with pytest.raises(ValueError, match="NOTIFICATION_REFERENCE"):
        _normalize({**ALERT, "NOTIFICATION_REFERENCE": None})


def test_source_url_falls_back_to_rasff_window_page():
    # With no enrichment, source_url is the deterministic public page (never null).
    row = _normalize(ALERT)
    assert row["source_url"] == (
        "https://webgate.ec.europa.eu/rasff-window/screen/notification/856736"
    )
    assert row["event_id"] == "856736"


def test_enrichment_attaches_national_url_and_actions(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=DETAIL)

    _mock_httpx(monkeypatch, handler)
    record = RasffRecord.model_validate(ALERT)
    assert enrich_records([record]) == 1
    # Prefers the recall measure's URL over the withdrawal measure's (which had none here). The
    # feed stores this one scheme-less; it must gain https:// or a frontend href treats it as a
    # site-relative path.
    assert record.enriched_url == "https://rappel.conso.gouv.fr/fiche-rappel/22514/Interne"
    assert record.enrichment_attempted is True

    row = normalize_rasff(record)
    assert row["source_url"] == "https://rappel.conso.gouv.fr/fiche-rappel/22514/Interne"
    # Both measures are recall-type actions (withdrawal + recall), surfaced as status in feed order.
    assert row["status"] == "withdrawal from the market; recall from consumer"


def test_enrichment_pool_counts_successes_and_skips_failures(monkeypatch):
    # The worker pool must enrich every record with a notif_id, tolerate per-record failures
    # without aborting the batch, and report only the successes — same contract as the old
    # sequential loop, now concurrent (the full history at ~1s/call is hours sequentially).
    def handler(request: httpx.Request) -> httpx.Response:
        if "/id/2/" in str(request.url):
            return httpx.Response(500)
        return httpx.Response(200, json=DETAIL)

    _mock_httpx(monkeypatch, handler)
    records = [
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 1, "NOTIFICATION_REFERENCE": "r.1"}),
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 2, "NOTIFICATION_REFERENCE": "r.2"}),
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 3, "NOTIFICATION_REFERENCE": "r.3"}),
        # No notif_id → nothing to fetch; must be skipped, not crash a worker.
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": None, "NOTIFICATION_REFERENCE": "r.4"}),
    ]
    assert enrich_records(records, workers=3) == 2
    assert records[0].enriched_url and records[2].enriched_url
    assert records[1].enriched_url is None  # the 500 — failed, others unaffected
    assert records[3].enrichment_attempted is False


def test_enrichment_finds_url_under_related_products(monkeypatch):
    # ~4% of no-URL notifications carry their only authority link under a *related* product's
    # measures (live-corpus audit) — the harvest must cover those, not just product.measures.
    detail = {
        "product": {
            "measures": [{"actionTaken": {"description": "withdrawal from the market"}}],
            "relatedProducts": [
                {
                    "measures": [
                        {
                            "actionTaken": {"description": "recall from consumer"},
                            "url": "https://www.lebensmittelwarnung.de/Meldungen/2026/06_Juni",
                        }
                    ]
                }
            ],
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=detail)

    _mock_httpx(monkeypatch, handler)
    record = RasffRecord.model_validate(ALERT)
    assert enrich_records([record]) == 1
    assert record.enriched_url == "https://www.lebensmittelwarnung.de/Meldungen/2026/06_Juni"
    # Actions merge across the primary and related products.
    assert record.enriched_actions == ["withdrawal from the market", "recall from consumer"]


def test_enrichment_malformed_200_body_fails_that_row_only(monkeypatch):
    # The SPA payload is undocumented and drift-prone: a 200 whose JSON is not the expected object
    # shape raises AttributeError/TypeError from the .get chains, which must fail that row only —
    # not abort the batch (and with it the whole daily ingest, after the official fetch succeeded).
    detail_with_string_measure = {"product": {"measures": [{"actionTaken": "recall"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        if "/id/1/" in str(request.url):
            return httpx.Response(200, json=["not", "an", "object"])
        if "/id/3/" in str(request.url):
            return httpx.Response(200, json=detail_with_string_measure)
        return httpx.Response(200, json=DETAIL)

    _mock_httpx(monkeypatch, handler)
    records = [
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 1, "NOTIFICATION_REFERENCE": "r.1"}),
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 2, "NOTIFICATION_REFERENCE": "r.2"}),
        RasffRecord.model_validate({**ALERT, "NOTIF_ID": 3, "NOTIFICATION_REFERENCE": "r.3"}),
    ]
    assert enrich_records(records, workers=3) == 1
    assert records[0].enriched_url is None
    assert records[1].enriched_url is not None
    assert records[2].enriched_url is None


def test_hazard_html_entities_are_unescaped_like_sibling_fields():
    # The hazard list goes through strip_html like subject/product/distribution_status (the #28
    # sibling-field sweep): entities must be unescaped before the hazard reaches reason_text and
    # the entity extractor.
    raw = {
        **BORDER,
        "NOTIF_SUBJECT": None,
        "HAZARD_CATEGORY_NAME": "Salmonella &amp; Listeria  - {pathogenic micro-organisms}",
    }
    row = _normalize(raw)
    assert row["reason_text"] == "Salmonella & Listeria in Aves"


def test_enrichment_failure_is_swallowed(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    _mock_httpx(monkeypatch, handler)
    record = RasffRecord.model_validate(ALERT)
    # A wholesale SPA outage yields zero enrichments but never raises; the record stays valid.
    assert enrich_records([record]) == 0
    assert record.enriched_url is None
    row = normalize_rasff(record)
    assert row["source_url"].startswith("https://webgate.ec.europa.eu/rasff-window/")


def test_fetch_paginates_filters_and_enriches(monkeypatch):
    page1 = {
        "value": [ALERT, BORDER],  # BORDER must be filtered out (not a recall)
        "nextLink": "https://api.datalake.sante.service.ec.europa.eu/rasff/next-page",
    }
    page2 = {"value": [{**ALERT, "NOTIFICATION_REFERENCE": "2026.5975"}], "nextLink": None}
    pages = iter([page1, page2])
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json=next(pages))

    _mock_httpx(monkeypatch, handler)
    records = fetch_rasff(days=7, enrich=False)
    refs = [r.reference for r in records]
    assert refs == ["2026.5974", "2026.5975"]  # both alerts kept, border dropped, both pages read
    # The datalake API 400s on a percent-encoded timestamp, so the colons must go over the wire
    # raw (NOTIF_DATE_FROM=…T00:00:00Z, never …T00%3A00%3A00Z). Guards the httpx-params regression
    # that broke the daily ingest.
    first = seen_urls[0]
    assert "NOTIF_DATE_FROM=" in first and first.endswith("T00:00:00Z")
    assert "%3A" not in first
    assert "NETWORK_DESC=RASFF" in first
    assert "api-version=v1.2" in first  # v1.1 was retired: it answers every query with a 500


def test_stats_payload_cached_before_by_affected_country_still_validates():
    # RecallStats gained by_affected_country for the EU map. rebuild_stats stores payloads as
    # snake_case model_dump(mode="json"); rows materialized before the field existed must keep
    # validating, since get_stats serves the cached payload until the next rebuild replaces it.
    legacy_payload = {
        "total": 0,
        "by_category": [],
        "by_month": [],
        "by_classification": [],
        "by_severity": [],
        "by_state": [],
        "by_company": [],
        "by_source": [],
        "by_entity": [],
        "anomalies": [],
        "forecast": [],
        "last_ingest_at": None,
    }
    assert RecallStats.model_validate(legacy_payload).by_affected_country == []


def test_enrichment_backfill_filters_the_source_the_normalizer_writes():
    # Guard the bug that made the enrichment backfill match zero rows: it filtered Recall.source on
    # the ingest-job id ("rasff_eu") instead of the RecallSource enum value the normalizer actually
    # writes ("rasff"). Compile the work-list query and assert it targets the written value and the
    # fallback host — DB-free, so it runs in the default suite.
    written_source = normalize_rasff(RasffRecord.model_validate(ALERT))["source"]
    sql = str(service._rasff_enrichment_stmt().compile(compile_kwargs={"literal_binds": True}))
    assert f"'{written_source}'" in sql  # 'rasff' — the value stored on the row
    assert "'rasff_eu'" not in sql  # never the ingest-job id
    assert RASFF_WINDOW_HOST in sql  # targets rows still on the RASFF Window fallback URL
