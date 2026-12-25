"""Tests for the DGOJ (Spain) national online operator register flow."""
import contextlib
import copy
import html
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import spain_register
from Intelligence.regulatory.routing import (
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import SpainAdapter
from Intelligence.regulatory.spain_register import (
    PARSER_VERSION,
    REGISTER_PAGE_URL,
    SPAIN_DGOJ_REGISTER_URL,
    SourceUnavailable,
    ValidationError,
    build_spain_index,
    compute_spain_changes,
    compute_spain_content_hash,
    fetch_spain_payload,
    main,
    parse_spain_directory_html,
    parse_spain_profile_html,
    parse_spain_register_payload,
    parse_spain_source_payload,
    refresh_spain_register,
    render_spain_register_text,
    validate_spain_register,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-25T12:00:00+00:00"
NO_WEBSITE_NOTE = "No posee un sitio web que ofrezca juego"
PROFILE_PREFIX = REGISTER_PAGE_URL + "/"


def _esc(value):
    return html.escape(str(value), quote=True)


def _profile_url(slug):
    return PROFILE_PREFIX + slug


def _resolution_row(date_value, description, links):
    date_text = "/".join(reversed(date_value.split("-")))
    link_html = ""
    if links:
        link_html = " " + " ".join(
            f'<a href="{_esc(href)}">Resolución</a>' for href in links
        )
    return (
        "<tr>"
        '<td headers="view-field-date-table-column" '
        'class="views-field views-field-field-date">'
        f'<time datetime="{_esc(date_value)}T12:00:00Z" class="datetime">'
        f"{_esc(date_text)}</time></td>"
        '<td headers="view-field-description-table-column" '
        'class="views-field views-field-field-description">'
        f"{_esc(description)}{link_html}</td>"
        "</tr>"
    )


def _profile_html(spec):
    name = spec["name"]
    general = spec.get("general", [])
    specific = spec.get("specific")
    domains = spec.get("domains") or []
    brands = spec.get("brand_names") or []
    phishing = spec.get("phishing", "Adherido")
    auth = spec.get("auth", "Sí")

    def licence_items(items):
        parts = []
        for item in items or []:
            if isinstance(item, tuple):
                label, href = item
                parts.append(
                    f'<li><a href="{_esc(href)}">{_esc(label)}</a></li>'
                )
            else:
                parts.append(f"<li>{_esc(item)}</li>")
        return "".join(parts)

    groups = []
    if general is not None:
        groups.append(
            '<div class="field__item col-md-6">'
            '<div class="item-list">'
            '<div class="field__label"> Licencias generales</div>'
            f"<ul>{licence_items(general)}</ul></div></div>"
        )
    if specific is not None:
        groups.append(
            '<div class="field__item col-md-6">'
            '<div class="item-list">'
            '<div class="field__label"> Licencias singulares</div>'
            f"<ul>{licence_items(specific)}</ul></div></div>"
        )
    taxon = (
        '<div class="field field--name-field-taxon-licences '
        'field--type-entity-reference field--label-hidden">'
        '<div class="field__items row">' + "".join(groups) + "</div></div>"
    )
    domain_block = ""
    if domains:
        items = "".join(
            '<div class="field__item">'
            f'<a href="{_esc(url)}" target="_blank">{_esc(url)}</a></div>'
            for url in domains
        )
        domain_block = (
            '<div class="row"><div class="col-md-12 field '
            'field--name-field-links field--type-link field--label-above">'
            '<h2 class="field__label"> Lista de dominios </h2>'
            f'<div class="field__items dgoj-column-2">{items}</div></div></div>'
        )
    auth_block = ""
    if auth is not None:
        auth_block = (
            '<div class="col-md-6 field field--name-field-boolean '
            'field--type-boolean field--label-above">'
            '<h2 class="field__label"> Autorización para desarrollar '
            "actividades publicitarias </h2>"
            f'<div class="field__item"><i class="micon dgojico-ok"></i> '
            f"{_esc(auth)}</div></div>"
        )
    phishing_block = (
        '<div class="row"><div class="col-md-6 field '
        'field--name-field-phishing-alert field--type-list-integer '
        'field--label-above">'
        '<h2 class="field__label"> Servicio Phishing Alert </h2>'
        '<div class="field__item"><i class="micon"></i> '
        f"{_esc(phishing)}</div></div>{auth_block}</div>"
        if auth is not None
        else '<div class="row"><div class="col-md-6 field '
        'field--name-field-phishing-alert field--type-list-integer '
        'field--label-above">'
        '<h2 class="field__label"> Servicio Phishing Alert </h2>'
        '<div class="field__item"><i class="micon"></i> '
        f"{_esc(phishing)}</div></div></div>"
    )
    brand_block = ""
    if brands:
        items = "".join(
            f'<div class="field__item"> {_esc(brand)} </div>'
            for brand in brands
        )
        brand_block = (
            '<div class="field field--name-field-txts '
            'field--type-string field--label-above">'
            '<h2 class="field__label"> Marca o denominación comercial </h2>'
            f'<div class="field__items">{items}</div></div>'
        )

    def resolution_table(section_title, rows):
        if rows is None:
            return ""
        body = "".join(
            _resolution_row(*row) for row in rows
        )
        return (
            f"<h2>{_esc(section_title)}</h2>"
            '<div class="views-element-container"><div class="view-content">'
            '<table class="table cols-2 d-table"><thead><tr>'
            '<th id="vdate" class="views-field views-field-field-date">'
            "Fecha</th>"
            '<th id="vdesc" class="views-field views-field-field-description">'
            "Descripción</th></tr></thead>"
            f"<tbody>{body}</tbody></table></div></div>"
        )

    societal = spec.get("societal_resolutions")
    licence_res = spec.get("licence_and_technical_resolutions", [])
    resolutions = resolution_table(
        "Resoluciones de operaciones societarias", societal
    ) + resolution_table(
        "Resoluciones relativas a licencias y sistemas técnicos", licence_res
    )
    comment = spec.get("comment", "")
    return (
        "<!doctype html><html lang=\"es\"><head>"
        f"<title>{_esc(name)} | Dirección General de Ordenación del Juego</title>"
        f'<link rel="canonical" href="http://www.ordenacionjuego.es/operadores-juego/operadores-licencia/operadores/{_esc(spec["slug"])}">'
        f'<meta name="description" content="{_esc(name)} operator profile">'
        "</head><body><main>"
        f'<div class="block"><h1><span class="dgoj-title-page"> {_esc(name)} '
        "</span></h1></div>"
        '<article class="node node--type-operator node--view-mode-full">'
        '<div class="node__content">'
        f"{taxon}{domain_block}{phishing_block}{brand_block}{resolutions}"
        "</div></article></main>"
        f"{comment}</body></html>"
    )


def _directory_page_html(
    rows,
    *,
    page_number=0,
    displayed_from=1,
    displayed_to=None,
    displayed_total=None,
    page_links=None,
    comment="",
):
    if displayed_to is None:
        displayed_to = displayed_from + len(rows) - 1 if rows else displayed_from - 1
    if displayed_total is None:
        displayed_total = displayed_to
    if page_links is None:
        page_links = [page_number]
    body_rows = []
    for row in rows:
        name = row["name"]
        slug = row["slug"]
        domains = row.get("domains") or []
        if domains:
            links = "".join(
                '<li><a href="{0}" target="_blank">{0}</a></li>'.format(_esc(url))
                for url in domains
            )
            links_html = f'<div class="item-list"><ul>{links}</ul></div>'
        else:
            links_html = _esc(row.get("note", NO_WEBSITE_NOTE))
        body_rows.append(
            "<tr>"
            '<td headers="view-title-table-column" '
            'class="views-field views-field-title">'
            f'<a href="/operadores-juego/operadores-licencia/operadores/'
            f'{_esc(slug)}" hreflang="es">{_esc(name)}</a></td>'
            '<td headers="view-field-links-table-column" '
            'class="views-field views-field-field-links">'
            f"{links_html}</td></tr>"
        )
    pager_links = "".join(
        f'<li class="page-item"><a href="?page={number}" class="page-link">'
        f"{number + 1}</a></li>"
        for number in sorted(page_links)
    )
    return (
        "<!doctype html><html lang=\"es\"><head>"
        "<title>Buscador de operadores | Dirección General de Ordenación del Juego</title>"
        f'<link rel="canonical" href="{_esc(REGISTER_PAGE_URL)}">'
        "</head><body><main>"
        '<div class="block"><h1>Buscador de operadores</h1>'
        '<form id="views-exposed-form-operators-page-operators"></form>'
        f"<div>Mostrando {displayed_from} - {displayed_to} de {displayed_total}</div>"
        '<table class="table cols-2 d-table"><thead><tr>'
        '<th class="views-field views-field-title">Operador</th>'
        '<th class="views-field views-field-field-links">Lista de dominios</th>'
        "</tr></thead><tbody>" + "".join(body_rows) + "</tbody></table>"
        f'<nav class="pager"><ul class="pagination js-pager__items">'
        f"{pager_links}</ul></nav></div></main>{comment}</body></html>"
    )


def _default_specs():
    return [
        {
            "slug": "op-one-ab",
            "name": "OP ONE AB",
            "general": [
                ("Apuestas", "/cmis/document/alfresco/doc-general"),
                "Otros juegos",
            ],
            "specific": [
                ("Black Jack", "/cmis/document/alfresco/doc-blackjack"),
                "Ruleta",
            ],
            "domains": [
                "https://www.alpha.es/es?lang=es",
                "https://www.shared.es",
            ],
            "brand_names": ["Alpha", "AlphaBet"],
            "phishing": "Adherido",
            "auth": "Sí",
            "societal_resolutions": [
                ("2020-01-01", "Transfer of licence", [
                    "/cmis/document/alfresco/societal1"
                ]),
            ],
            "licence_and_technical_resolutions": [
                ("2021-02-03", "Licence extension", [
                    "https://www.ordenacionjuego.es/cmis/document/alfresco/lic1",
                    "internal:/cmis/document/alfresco/lic2",
                ]),
                ("2021-03-04", "Renewal", []),
            ],
        },
        {
            "slug": "op-two-ltd",
            "name": "OP TWO LTD",
            "general": ["Otros juegos"],
            "specific": None,
            "domains": [],
            "brand_names": [],
            "phishing": "No aplica",
            "auth": None,
            "societal_resolutions": None,
            "licence_and_technical_resolutions": [
                ("2022-05-06", "Black Jack extension", [
                    "/cmis/document/alfresco/lic3"
                ]),
            ],
        },
        {
            "slug": "op-three-sa",
            "name": "OP THREE SA",
            "general": ["Apuestas"],
            "specific": ["Apuestas deportivas de contrapartida"],
            "domains": ["https://www.shared.es"],
            "brand_names": [],
            "phishing": "Adherido",
            "auth": "Sí",
            "societal_resolutions": None,
            "licence_and_technical_resolutions": [
                ("2023-07-08", "Licence variation", []),
            ],
        },
    ]


def _rows_from_specs(specs):
    rows = []
    for spec in specs:
        domains = spec.get("list_domains")
        if domains is None:
            domains = spec.get("domains") or []
        rows.append({
            "slug": spec.get("list_slug", spec["slug"]),
            "name": spec.get("list_name", spec["name"]),
            "domains": domains,
            "note": spec.get("list_note", NO_WEBSITE_NOTE if not domains else ""),
        })
    return rows


def _payload_from_specs(
    specs,
    *,
    page_size=None,
    profiles_override=None,
    directory_override=None,
    comment="",
    retrieved_at=RETRIEVED_AT,
):
    if page_size is None:
        rows = directory_override if directory_override is not None else _rows_from_specs(specs)
        total = len(rows)
        pages = [{
            "page_number": 0,
            "url": REGISTER_PAGE_URL,
            "html": _directory_page_html(
                rows,
                page_number=0,
                displayed_from=1,
                displayed_to=total,
                displayed_total=total,
                page_links=[0],
                comment=comment,
            ),
        }]
    else:
        rows = directory_override if directory_override is not None else _rows_from_specs(specs)
        total = len(rows)
        page_count = max(1, (total + page_size - 1) // page_size)
        pages = []
        for page_number in range(page_count):
            start = page_number * page_size
            chunk = rows[start:start + page_size]
            page_url = (
                REGISTER_PAGE_URL
                if page_number == 0
                else f"{REGISTER_PAGE_URL}?page={page_number}"
            )
            pages.append({
                "page_number": page_number,
                "url": page_url,
                "html": _directory_page_html(
                    chunk,
                    page_number=page_number,
                    displayed_from=start + 1,
                    displayed_to=start + len(chunk),
                    displayed_total=total,
                    page_links=list(range(page_count)),
                    comment=comment,
                ),
            })
    profiles = {}
    if profiles_override is not None:
        profiles = profiles_override
    else:
        for spec in specs:
            slug = spec["slug"]
            profiles[slug] = {
                "slug": slug,
                "url": _profile_url(slug),
                "html": _profile_html(spec),
            }
    return {
        "source_url": REGISTER_PAGE_URL,
        "retrieved_at": retrieved_at,
        "directory": {"pages": pages},
        "profiles": profiles,
    }


def _base_payload():
    return _payload_from_specs(_default_specs())


class SpainDirectoryParsingTests(unittest.TestCase):
    def test_parse_directory_page_extracts_operators_domains_and_pagination(self):
        specs = _default_specs()
        page = parse_spain_directory_html(
            _directory_page_html(
                _rows_from_specs(specs),
                page_number=0,
                displayed_from=1,
                displayed_to=3,
                displayed_total=3,
                page_links=[0, 1],
            ),
            source_url=REGISTER_PAGE_URL,
            page_number=0,
        )
        self.assertEqual(page["kind"], "operator_directory")
        self.assertEqual(page["displayed_from"], 1)
        self.assertEqual(page["displayed_to"], 3)
        self.assertEqual(page["displayed_total"], 3)
        self.assertEqual(page["total_pages"], 2)
        self.assertEqual(page["last_page"], 1)
        self.assertEqual(len(page["operators"]), 3)
        first, second, third = page["operators"]
        self.assertEqual(first["operator_name"], "OP ONE AB")
        self.assertEqual(first["profile_slug"], "op-one-ab")
        self.assertEqual(first["profile_url"], _profile_url("op-one-ab"))
        self.assertEqual(first["website_status"], "domains_listed")
        self.assertEqual(
            [item["domain"] for item in first["listed_domains"]],
            ["alpha.es", "shared.es"],
        )
        self.assertEqual(first["listed_domains"][0]["host"], "www.alpha.es")
        self.assertEqual(first["listed_domains"][0]["path"], "/es")
        self.assertEqual(first["listed_domains"][0]["query"], "lang=es")
        self.assertEqual(second["website_status"], "no_website_declared")
        self.assertEqual(second["website_note"], NO_WEBSITE_NOTE)
        self.assertEqual(second["listed_domains"], [])
        self.assertEqual(third["listed_domain_names"], ["shared.es"])
        self.assertEqual(page["warnings"], [])

    def test_parse_directory_page_errors_and_warnings(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_directory_html("")
        self.assertIn("empty_page:operator_directory", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_spain_directory_html(
                "<html><head><title>Just a moment...</title></head>"
                "<body>Enable JavaScript and cookies to continue</body></html>"
            )
        self.assertIn("challenge_detected:operator_directory", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_spain_directory_html("<html><body>no table</body></html>")
        self.assertIn("unexpected_page:operator_directory", str(ctx.exception))

        rows = _rows_from_specs(_default_specs()[:2])
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_directory_html(
                _directory_page_html(
                    rows,
                    displayed_from=1,
                    displayed_to=5,
                    displayed_total=5,
                    page_links=[0],
                )
            )
        self.assertIn("directory_page_count_mismatch:page=0", str(ctx.exception))

        duplicate_html = _directory_page_html(rows)
        duplicate_html = duplicate_html.replace(
            "op-two-ltd", "op-one-ab"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_directory_html(duplicate_html)
        self.assertIn("duplicate_operator_link:op-one-ab", str(ctx.exception))

        warning_rows = [{
            "slug": "weird-op",
            "name": "WEIRD OP",
            "domains": ["javascript:alert(1)"],
            "note": "",
        }]
        page = parse_spain_directory_html(
            _directory_page_html(warning_rows, page_links=[0])
        )
        self.assertTrue(any(
            item.startswith("invalid_domain_url:weird-op:javascript:")
            for item in page["warnings"]
        ))
        self.assertTrue(any(
            item.startswith("unexpected_website_note:weird-op:")
            for item in page["warnings"]
        ))
        self.assertEqual(page["operators"][0]["website_status"], "not_published")

        no_count_html = _directory_page_html(rows).replace(
            "Mostrando 1 - 2 de 2", ""
        )
        page = parse_spain_directory_html(no_count_html)
        self.assertIn("displayed_count_missing:page=0", page["warnings"])
        self.assertEqual(page["displayed_total"], None)


class SpainProfileParsingTests(unittest.TestCase):
    def test_parse_profile_extracts_licences_domains_brands_resolutions(self):
        spec = _default_specs()[0]
        parsed = parse_spain_profile_html(
            _profile_html(spec),
            source_url=_profile_url(spec["slug"]),
            slug=spec["slug"],
        )
        self.assertEqual(parsed["operator_name"], "OP ONE AB")
        self.assertEqual(
            parsed["operator_name_normalized"], "op one ab"
        )
        self.assertEqual(parsed["profile_slug"], "op-one-ab")
        self.assertEqual(parsed["profile_canonical_url"], (
            "http://www.ordenacionjuego.es/operadores-juego/"
            "operadores-licencia/operadores/op-one-ab"
        ))
        general = parsed["general_licences"]
        self.assertEqual([item["raw"] for item in general], [
            "Apuestas", "Otros juegos"
        ])
        self.assertEqual(general[0]["key"], "betting")
        self.assertEqual(general[0]["english"], "Betting")
        self.assertEqual(general[0]["document_url"], (
            "https://www.ordenacionjuego.es/cmis/document/alfresco/doc-general"
        ))
        self.assertIsNone(general[1]["document_url"])
        specific = parsed["specific_licences"]
        self.assertEqual(len(specific), 2)
        self.assertEqual(specific[0]["raw"], "Black Jack")
        self.assertEqual(specific[0]["key"], "blackjack")
        self.assertEqual(specific[0]["document_url"], (
            "https://www.ordenacionjuego.es/cmis/document/alfresco/doc-blackjack"
        ))
        self.assertEqual(specific[1]["key"], "roulette")
        self.assertEqual(len(parsed["domains"]), 2)
        first_domain = parsed["domains"][0]
        self.assertEqual(first_domain["raw"], "https://www.alpha.es/es?lang=es")
        self.assertEqual(first_domain["url"], "https://www.alpha.es/es?lang=es")
        self.assertEqual(first_domain["scheme"], "https")
        self.assertEqual(first_domain["host"], "www.alpha.es")
        self.assertEqual(first_domain["domain"], "alpha.es")
        self.assertEqual(first_domain["path"], "/es")
        self.assertEqual(first_domain["query"], "lang=es")
        self.assertEqual(parsed["brand_names"], ["Alpha", "AlphaBet"])
        self.assertEqual(parsed["phishing_alert"], {
            "raw": "Adherido", "status": "adhered", "adhered": True,
        })
        self.assertEqual(parsed["advertising_authorization"], {
            "raw": "Sí", "status": "authorized", "authorized": True,
        })
        societal = parsed["societal_resolutions"]
        self.assertEqual(len(societal), 1)
        self.assertEqual(societal[0]["date"], "2020-01-01")
        self.assertEqual(societal[0]["date_text"], "01/01/2020")
        self.assertEqual(societal[0]["description"], "Transfer of licence Resolución")
        self.assertEqual(societal[0]["document_urls"], [
            "https://www.ordenacionjuego.es/cmis/document/alfresco/societal1"
        ])
        licence_res = parsed["licence_and_technical_resolutions"]
        self.assertEqual(len(licence_res), 2)
        self.assertEqual(licence_res[0]["date"], "2021-02-03")
        self.assertEqual(licence_res[0]["document_urls"], [
            "https://www.ordenacionjuego.es/cmis/document/alfresco/lic1",
            "https://www.ordenacionjuego.es/cmis/document/alfresco/lic2",
        ])
        self.assertEqual(licence_res[1]["document_urls"], [])
        self.assertEqual(parsed["resolution_count"], 3)
        self.assertEqual(parsed["warnings"], [])
        self.assertEqual(len(parsed["data_sha256"]), 64)

    def test_parse_profile_optional_fields_and_warnings(self):
        spec = {
            "slug": "edge-op",
            "name": "EDGE OP",
            "general": ["Nuevo juego"],
            "specific": None,
            "domains": [],
            "brand_names": [],
            "phishing": "No aplica",
            "auth": None,
            "societal_resolutions": None,
            "licence_and_technical_resolutions": [],
        }
        parsed = parse_spain_profile_html(
            _profile_html(spec),
            source_url=_profile_url("edge-op"),
            slug="edge-op",
        )
        self.assertEqual(parsed["operator_name"], "EDGE OP")
        self.assertEqual(parsed["specific_licences"], [])
        self.assertEqual(parsed["general_licences"][0]["key"], "nuevo_juego")
        self.assertEqual(parsed["domains"], [])
        self.assertFalse(parsed["has_domains_field"])
        self.assertEqual(parsed["phishing_alert"]["status"], "not_applicable")
        self.assertEqual(parsed["advertising_authorization"], {
            "raw": None, "status": "not_published", "authorized": None,
        })
        self.assertEqual(parsed["societal_resolutions"], [])
        self.assertTrue(
            "unknown_general_licence_label:Nuevo juego" in parsed["warnings"]
        )

        invalid_domains_spec = dict(spec)
        invalid_domains_spec["domains"] = [
            "javascript:alert(1)",
            "https://www.Valid.Example/path",
        ]
        invalid_domains_spec["general"] = ["Apuestas"]
        invalid_html = _profile_html(invalid_domains_spec)
        parsed = parse_spain_profile_html(
            invalid_html, source_url=_profile_url("edge-op"), slug="edge-op"
        )
        self.assertEqual(len(parsed["domains"]), 1)
        self.assertEqual(parsed["domains"][0]["host"], "www.valid.example")
        self.assertEqual(parsed["domains"][0]["domain"], "valid.example")
        self.assertEqual(parsed["domains"][0]["path"], "/path")
        self.assertTrue(any(
            warning.startswith("invalid_domain_url:javascript:")
            for warning in parsed["warnings"]
        ))

        no_taxon_html = _profile_html(dict(spec, general=["Apuestas"]))
        no_taxon_html = no_taxon_html.replace(
            "field--name-field-taxon-licences",
            "field--name-field-taxon-missing",
        )
        parsed = parse_spain_profile_html(no_taxon_html)
        self.assertEqual(parsed["general_licences"], [])
        self.assertIn("missing_licence_taxonomy", parsed["warnings"])

    def test_parse_profile_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_profile_html("")
        self.assertIn("empty_page:operator_profile", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_spain_profile_html(
                "<html><title>Just a moment...</title></html>"
            )
        self.assertIn("challenge_detected:operator_profile", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_spain_profile_html("<html><body>no article</body></html>")
        self.assertIn("unexpected_page:operator_profile", str(ctx.exception))

        empty_name = _profile_html(_default_specs()[0]).replace(
            "OP ONE AB", "   "
        )
        # Ensure the marker remains and the heading becomes empty.
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_profile_html(empty_name)
        self.assertIn("empty_identifier:operator_profile:operator_name", str(ctx.exception))


class SpainSourceAndIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_spain_register_payload(payload or _base_payload(), now=NOW)

    def test_source_payload_merges_profiles_and_metadata(self):
        source = parse_spain_source_payload(_base_payload(), now=NOW)
        self.assertEqual(source["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(source["directory"]["declared_total"], 3)
        self.assertEqual(source["directory"]["listed_operators"], 3)
        self.assertEqual(len(source["operators"]), 3)
        self.assertEqual(
            source["documents"]["operator_directory"]["page_count"], 1
        )
        self.assertEqual(
            source["documents"]["operator_profiles"]["profile_count"], 3
        )
        self.assertEqual(source["warnings"], [
            "missing_advertising_authorization:OP TWO LTD"
        ])
        self.assertEqual(
            set(source["documents"]["operator_profiles"]["profiles"][0]),
            {"slug", "url", "sha256", "byte_length", "content_type", "http_status"},
        )

    def test_build_index_groups_licences_domains_and_resolutions(self):
        index = self._index()
        self.assertEqual(index["schema"], "spain_register/1")
        self.assertEqual(index["source_id"], "spain_dgoj")
        self.assertEqual(index["source_code"], "ES")
        self.assertEqual(index["parser_version"], PARSER_VERSION)
        self.assertEqual(index["filter"]["scope"], "national_online_operator_profiles")
        self.assertEqual(index["filter"]["included_scope"], [
            "national_online_operator_profiles"
        ])
        self.assertEqual(index["filter"]["excluded_scope"], [
            "regional_land_based_gaming", "state_lotteries"
        ])
        self.assertTrue(index["filter"]["applied"])
        counts = index["counts"]
        self.assertEqual(counts, {
            "directory_operators": 3,
            "operators": 3,
            "general_licences": 4,
            "specific_licences": 3,
            "operators_with_general_licences": 3,
            "operators_with_specific_licences": 2,
            "operators_with_both_general_and_specific": 2,
            "licence_document_links": 2,
            "operators_with_licence_document_links": 1,
            "brand_entries": 2,
            "unique_brands": 2,
            "operators_with_brands": 1,
            "domains": 3,
            "unique_domains": 2,
            "domains_with_multiple_operators": 1,
            "operators_without_domains": 1,
            "operators_with_no_website_declared": 1,
            "operators_with_phishing_alert": 2,
            "operators_phishing_alert_not_applicable": 1,
            "operators_with_advertising_authorization": 2,
            "operators_not_advertising_authorized": 0,
            "operators_missing_advertising_authorization": 1,
            "societal_resolutions": 1,
            "licence_and_technical_resolutions": 4,
            "total_resolutions": 5,
            "operators_with_societal_resolutions": 1,
            "operators_with_licence_and_technical_resolutions": 3,
            "operators_with_review_required": 0,
        })
        self.assertEqual(index["warnings"], [
            "missing_advertising_authorization:OP TWO LTD"
        ])
        operators = {item["profile_slug"]: item for item in index["operators"]}
        one = operators["op-one-ab"]
        self.assertTrue(one["operator_id"].startswith("es-operator-"))
        self.assertEqual(one["status"], "listed")
        self.assertEqual(one["website_status"], "domains_listed")
        self.assertEqual(one["domain_names"], ["alpha.es", "shared.es"])
        self.assertEqual(
            one["licence_keys"],
            ["betting", "blackjack", "other_games", "roulette"],
        )
        self.assertEqual(
            one["general_licences"][0]["document_url"],
            "https://www.ordenacionjuego.es/cmis/document/alfresco/doc-general",
        )
        best_domain = one["domains"][0]
        self.assertTrue(best_domain["link_id"].startswith("es-domain-link-"))
        self.assertEqual(best_domain["domain"], "alpha.es")
        self.assertEqual(len(one["societal_resolutions"]), 1)
        self.assertEqual(len(one["licence_and_technical_resolutions"]), 2)
        self.assertEqual(one["resolution_count"], 3)
        two = operators["op-two-ltd"]
        self.assertEqual(two["website_status"], "no_website_declared")
        self.assertEqual(two["website_note"], NO_WEBSITE_NOTE)
        self.assertEqual(two["domains"], [])
        self.assertEqual(two["specific_licences"], [])
        self.assertEqual(two["phishing_alert"]["status"], "not_applicable")
        self.assertEqual(
            two["advertising_authorization"]["status"], "not_published"
        )
        self.assertFalse(two["review_required"])
        self.assertEqual(index["domains"][0]["domain"], "alpha.es")
        shared = next(item for item in index["domains"] if item["domain"] == "shared.es")
        self.assertEqual(shared["operator_count"], 2)
        self.assertEqual(shared["link_count"], 2)
        self.assertTrue(shared["is_multi_operator"])
        self.assertEqual(shared["hosts"], ["www.shared.es"])
        self.assertEqual(shared["operator_names"], ["OP ONE AB", "OP THREE SA"])
        self.assertEqual(index["status_counts"]["operators"], {"listed": 3})
        self.assertEqual(
            index["status_counts"]["licence_categories"]["general"],
            {"Apuestas": 2, "Otros juegos": 2},
        )
        self.assertEqual(
            index["status_counts"]["licence_categories"]["specific"],
            {
                "Apuestas deportivas de contrapartida": 1,
                "Black Jack": 1,
                "Ruleta": 1,
            },
        )
        self.assertEqual(validate_spain_register(index), [])
        text = render_spain_register_text(index)
        for marker in (
            "OPERATORS, LICENCES AND RESOLUTIONS",
            "DOMAINS",
            "SCOPE FILTER SUMMARY",
            "OP ONE AB",
            "OP TWO LTD",
            "General licence: Apuestas [betting] (Betting)",
            "Specific licence: Black Jack [blackjack] (Blackjack)",
            "Website note: No posee un sitio web que ofrezca juego",
            "Societal resolution: 2020-01-01",
            "Licence/technical resolution: 2021-02-03",
            "shared.es | operators=2",
            "Included scope: national_online_operator_profiles",
            "Excluded scope: regional_land_based_gaming, state_lotteries",
        ):
            self.assertIn(marker, text)

    def test_parse_payload_reports_review_for_list_profile_disagreements(self):
        specs = _default_specs()
        specs[0]["list_name"] = "OP ONE DIFFERENT"
        specs[0]["list_domains"] = ["https://different.example"]
        specs[1]["list_domains"] = ["https://only-on-list.example"]
        specs[2]["list_domains"] = []
        specs[2]["list_note"] = NO_WEBSITE_NOTE
        payload = _payload_from_specs(specs)
        index = self._index(payload)
        operators = {item["profile_slug"]: item for item in index["operators"]}
        one = operators["op-one-ab"]
        self.assertEqual(one["operator_name"], "OP ONE AB")
        self.assertEqual(set(one["operator_name_variants"]), {
            "OP ONE AB", "OP ONE DIFFERENT"
        })
        self.assertTrue(one["review_required"])
        self.assertIn("operator_name_mismatch", one["review_reasons"])
        self.assertIn("list_profile_domain_mismatch", one["review_reasons"])
        self.assertTrue(any(
            warning.startswith("operator_name_mismatch:OP ONE AB:OP ONE DIFFERENT")
            for warning in index["warnings"]
        ))
        two = operators["op-two-ltd"]
        self.assertTrue(two["review_required"])
        self.assertIn("profile_missing_domains_but_list_has_links", two["review_reasons"])
        three = operators["op-three-sa"]
        self.assertEqual(three["website_status"], "domains_listed")
        self.assertTrue(three["review_required"])
        self.assertIn("profile_has_domains_but_list_says_none", three["review_reasons"])
        self.assertEqual(index["counts"]["operators_with_review_required"], 3)
        validate_spain_register(index)

    def test_source_payload_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload("not a dict")
        self.assertIn("invalid_payload", str(ctx.exception))

        payload = _base_payload()
        payload.pop("directory")
        payload.pop("pages", None)
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("missing_page:operator_directory", str(ctx.exception))

        payload = _base_payload()
        payload["directory"]["pages"] = []
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("missing_page:operator_directory", str(ctx.exception))

        payload = _base_payload()
        payload["directory"]["pages"][0]["html"] = _directory_page_html(
            _rows_from_specs(_default_specs()),
            displayed_from=1,
            displayed_to=3,
            displayed_total=3,
            page_links=[0, 1],
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("incomplete_directory_pages:missing=1", str(ctx.exception))

        payload = _base_payload()
        payload["profiles"].pop("op-one-ab")
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("missing_profile:op-one-ab", str(ctx.exception))

        payload = _base_payload()
        payload.pop("profiles")
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("missing_document:operator_profiles", str(ctx.exception))

        payload = _base_payload()
        payload["profiles"]["op-one-ab"]["html"] = (
            "<html><body>no article</body></html>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("invalid_profile:op-one-ab:unexpected_page", str(ctx.exception))

        payload = _base_payload()
        payload["profiles"]["extra-op"] = {
            "slug": "extra-op",
            "url": _profile_url("extra-op"),
            "html": _profile_html({
                "slug": "extra-op", "name": "EXTRA OP",
                "general": ["Apuestas"], "specific": None,
                "domains": [], "brand_names": [],
                "societal_resolutions": None,
                "licence_and_technical_resolutions": [],
            }),
        }
        source = parse_spain_source_payload(payload)
        self.assertIn("unused_profile:extra-op", source["warnings"])

        duplicate_profiles = [
            {
                "slug": "op-one-ab",
                "url": _profile_url("op-one-ab"),
                "html": _profile_html(_default_specs()[0]),
            },
            {
                "slug": "op-one-ab",
                "url": _profile_url("op-one-ab-copy"),
                "html": _profile_html(_default_specs()[0]),
            },
        ]
        payload = _base_payload()
        payload["profiles"] = duplicate_profiles
        with self.assertRaises(ValidationError) as ctx:
            parse_spain_source_payload(payload)
        self.assertIn("duplicate_identifier:operator_profiles:op-one-ab", str(ctx.exception))

    def test_content_hash_ignores_cosmetics_and_row_order(self):
        source = parse_spain_source_payload(_base_payload(), now=NOW)
        first_hash, components = compute_spain_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {"documents", "scope", "operators"})
        payload = _base_payload()
        payload["retrieved_at"] = "2026-12-26T00:00:00+00:00"
        specs = list(reversed(_default_specs()))
        for spec in specs:
            spec["comment"] = "\n<!-- cosmetic wrapper -->"
        payload["directory"]["pages"][0]["html"] = _directory_page_html(
            list(reversed(_rows_from_specs(_default_specs()))),
            comment="\n<!-- cosmetic directory wrapper -->",
        )
        payload["profiles"] = {
            spec["slug"]: {
                "slug": spec["slug"],
                "url": _profile_url(spec["slug"]),
                "sha256": "0" * 64,
                "html": _profile_html(spec),
            }
            for spec in specs
        }
        second_source = parse_spain_source_payload(payload, now=NOW)
        second_hash, second_components = compute_spain_content_hash(second_source)
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        changed_specs = _default_specs()
        changed_specs[0]["domains"] = ["https://www.alpha-new.es"]
        changed_specs[0]["brand_names"] = ["Alpha", "AlphaBet", "AlphaNew"]
        changed_payload = _payload_from_specs(changed_specs)
        third_hash, third_components = compute_spain_content_hash(
            parse_spain_source_payload(changed_payload, now=NOW)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(
            third_components["operators"], components["operators"]
        )
        self.assertEqual(third_components["documents"], components["documents"])

        changed_licences = _default_specs()
        changed_licences[1]["general"] = ["Apuestas"]
        fourth_hash, fourth_components = compute_spain_content_hash(
            parse_spain_source_payload(
                _payload_from_specs(changed_licences), now=NOW
            )
        )
        self.assertNotEqual(fourth_hash, first_hash)
        self.assertNotEqual(
            fourth_components["operators"], components["operators"]
        )

        changed_resolution = _default_specs()
        changed_resolution[0]["licence_and_technical_resolutions"][1] = (
            "2021-03-04", "Renewal amended", []
        )
        fifth_hash, _ = compute_spain_content_hash(
            parse_spain_source_payload(
                _payload_from_specs(changed_resolution), now=NOW
            )
        )
        self.assertNotEqual(fifth_hash, first_hash)


class SpainValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_spain_register_payload(payload or _base_payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        cases = []
        index = self._index()
        index["counts"]["operators"] = 99
        cases.append((index, "count_mismatch:operators"))

        index = self._index()
        index["tables"]["operator_profiles"]["present"] = False
        cases.append((index, "missing_required_page:operator_profiles"))

        index = self._index()
        index["filter"]["applied"] = False
        cases.append((index, "missing_filter_metadata"))

        index = self._index()
        index["filter"]["included_scope"] = ["everything"]
        cases.append((index, "invalid_filter_included_scope"))

        index = self._index()
        index["filter"]["excluded_scope"] = ["state_lotteries"]
        cases.append((index, "invalid_filter_excluded_scope"))

        index = self._index()
        index["operators"][0]["status"] = "active"
        cases.append((index, "unexpected_status:operators:"))

        index = self._index()
        index["operators"].append(copy.deepcopy(index["operators"][0]))
        cases.append((index, "duplicate_identifier:operators:"))

        index = self._index()
        index["operators"][0]["general_licences"].append(
            copy.deepcopy(index["operators"][0]["general_licences"][0])
        )
        cases.append((index, "duplicate_identifier:licences:"))

        index = self._index()
        index["operators"][0]["domains"][0]["domain"] = "wrong.example"
        cases.append((index, "domain_mismatch:operators:"))

        index = self._index()
        index["operators"][2]["domains"][0]["link_id"] = (
            index["operators"][0]["domains"][0]["link_id"]
        )
        cases.append((index, "duplicate_identifier:domains:"))

        index = self._index()
        index["domains"][0]["link_count"] = 99
        cases.append((index, "link_count_mismatch:domains:"))

        index = self._index()
        index["operators"][0]["domains"][0]["operator_id"] = "es-operator-missing"
        cases.append((index, "operator_id_mismatch:domains:"))

        index = self._index()
        index["operators"][0]["societal_resolutions"][0]["date"] = "2020/01/01"
        cases.append((index, "invalid_date:resolutions:"))

        index = self._index()
        index["operators"][0]["societal_resolutions"][0]["description"] = ""
        cases.append((index, "empty_description:resolutions:"))

        index = self._index()
        index["operators"][0]["review_required"] = "yes"
        cases.append((index, "invalid_review_required:operators:"))

        for candidate, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValidationError) as ctx:
                    validate_spain_register(candidate)
                self.assertIn(expected, str(ctx.exception))

    def test_validate_drop_ratio_and_decrease_warning(self):
        previous = self._index()
        spec = _default_specs()[0]
        current = self._index(_payload_from_specs([spec]))
        self.assertEqual(current["counts"]["operators"], 1)
        with self.assertRaises(ValidationError) as ctx:
            validate_spain_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_spain_register(current, previous, max_drop_ratio=0.95)
        self.assertTrue(any(
            item.startswith("count_decreased:operators:3->1")
            for item in warnings
        ))


class SpainFetchTests(unittest.TestCase):
    def test_fetch_payload_paginates_and_downloads_every_profile(self):
        specs = _default_specs()[:2]
        pages_payload = _payload_from_specs(specs, page_size=1)
        responses = {}
        for page in pages_payload["directory"]["pages"]:
            responses[page["url"]] = (
                page["html"].encode("utf-8"),
                {"content-type": "text/html; charset=utf-8"},
                200,
            )
        for slug, entry in pages_payload["profiles"].items():
            responses[entry["url"]] = (
                entry["html"].encode("utf-8"),
                {"content-type": "text/html; charset=utf-8"},
                200,
            )
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return responses[url]

        sleep_calls = []
        with mock.patch.object(
            spain_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            spain_register.time, "sleep", side_effect=sleep_calls.append
        ):
            fetched = fetch_spain_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [
            REGISTER_PAGE_URL,
            REGISTER_PAGE_URL + "?page=1",
            _profile_url("op-one-ab"),
            _profile_url("op-two-ltd"),
        ])
        self.assertEqual(sleep_calls, [0.5, 0.5, 0.5])
        self.assertEqual(len(fetched["requests"]), 4)
        self.assertEqual(
            [item["kind"] for item in fetched["requests"]],
            ["directory_page", "directory_page", "operator_profile", "operator_profile"],
        )
        self.assertEqual(
            fetched["directory"]["pages"][1]["url"],
            REGISTER_PAGE_URL + "?page=1",
        )
        self.assertEqual(set(fetched["profiles"]), {"op-one-ab", "op-two-ltd"})
        index = parse_spain_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["operators"], 2)
        self.assertEqual(index["counts"]["domains"], 2)
        validate_spain_register(index)

    def test_fetch_retries_and_rejects_challenges_or_unexpected_profiles(self):
        page_bytes = _directory_page_html(
            _rows_from_specs(_default_specs()[:1]), page_links=[0]
        ).encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (page_bytes, {"content-type": "text/html; charset=utf-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            spain_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            spain_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = spain_register._fetch_html_with_retries(
                REGISTER_PAGE_URL,
                timeout=5,
                max_retries=2,
                label="directory:page:0",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, page_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            spain_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                spain_register._fetch_html_with_retries(
                    REGISTER_PAGE_URL,
                    timeout=5,
                    max_retries=0,
                    label="directory:page:0",
                )
        self.assertIn("challenge_detected:directory:page:0", str(ctx.exception))

        with mock.patch.object(
            spain_register,
            "_http_get_once",
            return_value=(
                b"<html>content</html>",
                {"content-type": "application/json"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                spain_register._fetch_html_with_retries(
                    REGISTER_PAGE_URL,
                    timeout=5,
                    max_retries=0,
                    label="directory:page:0",
                )
        self.assertIn("unexpected_content_type:directory:page:0", str(ctx.exception))

        with mock.patch.object(
            spain_register,
            "_http_get_once",
            return_value=(b"not found", {"content-type": "text/html"}, 404),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                spain_register._fetch_html_with_retries(
                    REGISTER_PAGE_URL,
                    timeout=5,
                    max_retries=0,
                    label="directory:page:0",
                )
        self.assertIn("http_404:directory:page:0", str(ctx.exception))

        page_html = _directory_page_html(
            _rows_from_specs(_default_specs()[:1]), page_links=[0]
        )

        def bad_profile_http(url, *, timeout):
            if url == REGISTER_PAGE_URL:
                return (
                    page_html.encode("utf-8"),
                    {"content-type": "text/html"},
                    200,
                )
            return (
                b"<html><body>unexpected page</body></html>",
                {"content-type": "text/html"},
                200,
            )

        with mock.patch.object(
            spain_register, "_http_get_once", side_effect=bad_profile_http
        ), mock.patch.object(spain_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_spain_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("unexpected_response:profile:op-one-ab", str(ctx.exception))

        def bad_directory_http(url, *, timeout):
            return (
                b"<html><body>not a directory</body></html>",
                {"content-type": "text/html"},
                200,
            )

        with mock.patch.object(
            spain_register, "_http_get_once", side_effect=bad_directory_http
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_spain_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("invalid_directory_page:0:", str(ctx.exception))

        def short_directory_http(url, *, timeout):
            if url.endswith("?page=1"):
                html_text = _directory_page_html(
                    [],
                    page_number=1,
                    displayed_from=2,
                    displayed_to=1,
                    displayed_total=2,
                    page_links=[0, 1],
                )
            else:
                html_text = _directory_page_html(
                    _rows_from_specs(_default_specs()[:1]),
                    displayed_from=1,
                    displayed_to=1,
                    displayed_total=2,
                    page_links=[0, 1],
                )
            return html_text.encode("utf-8"), {"content-type": "text/html"}, 200

        with mock.patch.object(
            spain_register, "_http_get_once", side_effect=short_directory_http
        ), mock.patch.object(spain_register.time, "sleep"):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_spain_payload(timeout=5, request_delay=0, max_retries=0)
        self.assertIn("incomplete_directory_pagination:declared=2:parsed=1", str(ctx.exception))


class SpainPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "spain"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        summary = refresh_spain_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
            keep_raw=True,
        )
        self.assertEqual(summary["status"], "published")
        self.assertEqual(summary["counts"]["operators"], 3)
        self.assertEqual(summary["counts"]["domains"], 3)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], "spain_refresh_manifest/1")
        self.assertEqual(latest["source_id"], "spain_dgoj")
        self.assertEqual(latest["source_code"], "ES")
        self.assertEqual(latest["parser_version"], PARSER_VERSION)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(set(latest["component_hashes"]), {
            "documents", "scope", "operators"
        })
        self.assertEqual(latest["source_url"], REGISTER_PAGE_URL)
        self.assertTrue(latest["files"]["raw_dir"])
        raw_dir = self.root / latest["files"]["raw_dir"]
        self.assertTrue((raw_dir / "directory" / "page_0.html").is_file())
        self.assertTrue((raw_dir / "profiles" / "op-one-ab.html").is_file())
        self.assertTrue((raw_dir / "profiles" / "op-two-ltd.html").is_file())
        self.assertTrue((raw_dir / "directory.json").is_file())
        self.assertTrue((raw_dir / "profiles.json").is_file())
        self.assertTrue((raw_dir / "requests.json").is_file())
        index = json.loads(
            Path(summary["files"]["index_json"]).read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["run_id"], summary["run_id"])
        self.assertEqual(index["counts"]["operators"], 3)
        text = Path(summary["files"]["index_txt"]).read_text(encoding="utf-8")
        for marker in (
            "OPERATORS, LICENCES AND RESOLUTIONS",
            "SCOPE FILTER SUMMARY",
            "OP ONE AB",
            "General licence: Apuestas [betting] (Betting)",
            "Excluded scope: regional_land_based_gaming, state_lotteries",
        ):
            self.assertIn(marker, text)
        self.assertEqual(
            [
                json.loads(line)["status"]
                for line in (self.root / "runs.jsonl").read_text(
                    encoding="utf-8"
                ).splitlines()
            ],
            ["published"],
        )
        self.assertFalse((self.root / ".staging").exists())

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_spain_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        specs = _default_specs()
        for spec in specs:
            spec["comment"] = "\n<!-- cosmetic profile wrapper -->"
        payload = _payload_from_specs(
            specs,
            comment="\n<!-- cosmetic directory wrapper -->",
            retrieved_at="2026-12-25T12:30:00+00:00",
        )
        second = refresh_spain_register(
            output_root=self.root,
            payload=payload,
            now=datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(second["content_hash"], first["content_hash"])
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], RETRIEVED_AT)
        self.assertEqual(latest["last_observed_at"], "2026-12-25T13:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_spain_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        changed_specs = _default_specs()
        changed_specs[0]["domains"] = ["https://www.alpha-new.es"]
        changed_specs[0]["general"] = ["Apuestas", "Otros juegos", "Concursos"]
        changed_specs[0]["brand_names"] = ["Alpha", "AlphaBet", "AlphaNew"]
        changed_specs[0]["societal_resolutions"].append(
            ("2024-09-10", "New societal resolution", [])
        )
        changed_specs[2]["auth"] = "No"
        changed_specs[2]["phishing"] = "No aplica"
        changed_specs.append({
            "slug": "op-four-sa",
            "name": "OP FOUR SA",
            "general": ["Apuestas"],
            "specific": ["Bingo"],
            "domains": ["https://www.four.es"],
            "brand_names": ["Four"],
            "phishing": "Adherido",
            "auth": "Sí",
            "societal_resolutions": None,
            "licence_and_technical_resolutions": [],
        })
        second = refresh_spain_register(
            output_root=self.root,
            payload=_payload_from_specs(changed_specs),
            now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["operators_removed"], 0)
        self.assertEqual(changes["licence_change_count"], 1)
        self.assertGreaterEqual(changes["brand_change_count"], 1)
        self.assertGreaterEqual(changes["societal_resolutions_added_count"], 1)
        self.assertGreaterEqual(changes["domain_links_added_count"], 2)
        self.assertGreaterEqual(changes["domain_links_removed_count"], 2)
        self.assertEqual(changes["domains_added"], ["alpha-new.es", "four.es"])
        self.assertEqual(changes["domains_removed"], ["alpha.es"])
        self.assertEqual(changes["website_status_changes"], [])
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        self.assertEqual(second["counts"]["operators"], 4)
        self.assertEqual(second["counts"]["operators_not_advertising_authorized"], 1)
        self.assertEqual(second["counts"]["operators_phishing_alert_not_applicable"], 2)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_spain_register(
            output_root=self.root,
            payload=_base_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")

        smaller = _payload_from_specs([_default_specs()[0]])
        with self.assertRaises(ValidationError) as ctx:
            refresh_spain_register(
                output_root=self.root,
                payload=smaller,
                now=datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        broken = _base_payload()
        broken["profiles"].pop("op-one-ab")
        with self.assertRaises(ValidationError) as ctx:
            refresh_spain_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_profile:op-one-ab", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:directory:page:0")

        with self.assertRaises(SourceUnavailable):
            refresh_spain_register(
                output_root=self.root,
                fetcher=failing_fetcher,
                now=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        self.assertEqual(len(list((self.root / "failed").glob("*.json"))), 3)
        self.assertEqual(first["status"], "published")

    def test_cli_payload_json(self):
        payload_path = Path(self.tmp.name) / "payload.json"
        payload_path.write_text(
            json.dumps(_base_payload(), ensure_ascii=False), encoding="utf-8"
        )
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(payload_path),
            ])
        self.assertEqual(code, 0)
        output = json.loads(stdout.getvalue())
        self.assertEqual(output["status"], "published")
        self.assertEqual(output["counts"]["operators"], 3)

        bad_path = Path(self.tmp.name) / "bad.json"
        bad_path.write_text(json.dumps({"source_url": REGISTER_PAGE_URL}), encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(bad_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")


class SpainAdapterTests(unittest.TestCase):
    def test_adapter_matches_shared_domain_to_both_operators(self):
        specs = _default_specs()
        payload = _payload_from_specs(specs)
        result = SpainAdapter().collect("shared.es", [], payload=payload)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 2)
        names = sorted(item["holder_name"] for item in result["records"])
        self.assertEqual(names, ["OP ONE AB", "OP THREE SA"])
        for record in result["records"]:
            self.assertIsNone(record["license_number"])
            self.assertEqual(record["jurisdiction"], "Spain")
            self.assertEqual(record["source_id"], "spain_dgoj")
            self.assertEqual(record["entity_match_basis"], "domain")
            self.assertTrue(record["source_url"].startswith(PROFILE_PREFIX))
            self.assertIn("shared.es", record["domains"])
            self.assertEqual(record["status"], "listed")
            self.assertEqual(
                record["license_type"],
                "DGOJ national online operator licences (general and specific)",
            )
            self.assertIn(
                record["metadata"]["source_comparison_review_required"],
                {False, True},
            )
        one = next(item for item in result["records"] if item["holder_name"] == "OP ONE AB")
        self.assertEqual(one["brand_names"], ["Alpha", "AlphaBet"])
        self.assertIn("General: Apuestas", one["activities"])
        self.assertIn("Specific: Black Jack", one["activities"])
        self.assertEqual(one["metadata"]["website_status"], "domains_listed")
        self.assertEqual(
            one["metadata"]["general_licences"][0]["document_url"],
            "https://www.ordenacionjuego.es/cmis/document/alfresco/doc-general",
        )
        self.assertEqual(len(one["metadata"]["societal_resolutions"]), 1)
        self.assertEqual(len(one["metadata"]["licence_and_technical_resolutions"]), 2)

    def test_adapter_name_match_and_no_website_preservation(self):
        payload = _base_payload()
        result = SpainAdapter().collect(
            "unrelated.example", ["OP TWO LTD"], payload=payload
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        record = result["records"][0]
        self.assertEqual(record["holder_name"], "OP TWO LTD")
        self.assertEqual(record["entity_match_basis"], "company_name")
        self.assertEqual(record["domains"], [])
        self.assertEqual(
            record["metadata"]["website_status"], "no_website_declared"
        )
        self.assertEqual(
            record["metadata"]["website_note"], NO_WEBSITE_NOTE
        )
        self.assertEqual(
            record["metadata"]["advertising_authorization"]["status"],
            "not_published",
        )
        self.assertIn(
            "missing_advertising_authorization:OP TWO LTD",
            result["warnings"],
        )

        no_match = SpainAdapter().collect(
            "unknown.example", ["Unknown Ltd"], payload=payload
        )
        self.assertEqual(no_match["status"], "no_match")
        self.assertEqual(no_match["record_count"], 0)

        review_specs = _default_specs()
        review_specs[0]["list_name"] = "OP ONE DIFFERENT"
        review_result = SpainAdapter().collect(
            "alpha.es", [], payload=_payload_from_specs(review_specs)
        )
        self.assertEqual(review_result["status"], "completed")
        self.assertTrue(review_result["records"][0]["review_required"])
        self.assertTrue(
            review_result["records"][0]["metadata"]
            ["source_comparison_review_required"]
        )

    def test_adapter_offline_html_and_profiles_and_fetch_failure(self):
        specs = _default_specs()[:1]
        payload = _payload_from_specs(specs)
        result = SpainAdapter().collect(
            "alpha.es",
            [],
            html=payload["directory"]["pages"][0]["html"],
            profiles={"op-one-ab": _profile_html(specs[0])},
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["record_count"], 1)
        self.assertEqual(result["records"][0]["holder_name"], "OP ONE AB")

        missing_profiles = SpainAdapter().collect(
            "alpha.es", [], html=payload["directory"]["pages"][0]["html"]
        )
        self.assertEqual(missing_profiles["status"], "unavailable")
        self.assertIn(
            "profiles_payload_required_for_offline_collection",
            missing_profiles["reason"],
        )

        with mock.patch(
            "Intelligence.regulatory.spain_register.fetch_spain_payload",
            side_effect=SourceUnavailable("fetch_failed"),
        ):
            unavailable = SpainAdapter().collect("example.com", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("spain_dgoj", REGISTER_PAGE_URL)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        profile = source_authenticity(
            "spain_dgoj", _profile_url("op-one-ab")
        )
        self.assertTrue(profile["verified"])
        spoof = source_authenticity(
            "spain_dgoj", "https://spoof.example/operadores"
        )
        self.assertFalse(spoof["verified"])

        plan = build_regulatory_plan(
            "example.com",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "DGOJ",
                                    "jurisdiction": "Spain",
                                    "license_number": "ES-ONLINE-1",
                                }]
                            }
                        }
                    }
                },
                "entity_resolution": {},
            },
            entity_resolution={},
            company_name="Example Ltd",
        )
        self.assertIn("spain_dgoj", plan["selected_source_ids"])
        self.assertEqual(plan["selected_source_ids"], ["spain_dgoj"])

        plan_aliases = build_regulatory_plan(
            "example.com",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        # No claims -> nothing selected, including Spain.
        self.assertNotIn("spain_dgoj", plan_aliases["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
