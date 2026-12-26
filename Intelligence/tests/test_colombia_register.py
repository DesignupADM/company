"""Tests for the Coljuegos Colombia (CO) online operator register flow."""
import contextlib
import copy
import hashlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from Intelligence.regulatory import colombia_register
from Intelligence.regulatory.colombia_register import (
    COLOMBIA_COLJUEGOS_URL,
    MANIFEST_SCHEMA,
    SOURCE_ID,
    SourceUnavailable,
    ValidationError,
    build_colombia_index,
    compute_colombia_changes,
    compute_colombia_content_hash,
    fetch_colombia_payload,
    main,
    parse_colombia_operators_html,
    parse_colombia_register_payload,
    parse_colombia_source_payload,
    refresh_colombia_register,
    render_colombia_register_text,
    validate_colombia_register,
)
from Intelligence.regulatory.routing import (
    OFFICIAL_SOURCES,
    build_regulatory_plan,
    source_authenticity,
)
from Intelligence.regulatory.sources import (
    ColombiaAdapter,
    ColjuegosAdapter,
    ColombiaColjuegosAdapter,
    get_adapters,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
RETRIEVED_AT = "2026-12-26T12:00:00+00:00"


def _contract_url(file_id):
    return (
        "https://www.coljuegos.gov.co/loader.php?lServicio=Tools2"
        "&lTipo=descargas&lFuncion=descargar"
        f"&idFile={file_id}&id_comunidad=portal"
    )


def _escape_amp(url):
    return url.replace("&", "&amp;")


def _live_rows():
    return [
        {
            "row_number": 1,
            "company": "Aquila Global Group S.A.S.",
            "website_text": "Wplay.co",
            "website_href": "https://www.wplay.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305740))}">'
                "Contrato 2182 - Aquila Global Group</a>"
            ),
            "contract_text": "Contrato 2182 - Aquila Global Group",
            "contact_html": (
                '<div>Sitio Web: <a href="https://apuestas.wplay.co/es">'
                "https://apuestas.wplay.co/es</a></div>"
                '<div>Blog: <a href="https://blog.wplay.co/">'
                "https://blog.wplay.co/</a></div>"
                '<div><strong>Redes Sociales:</strong></div><ul>'
                '<li>Instagram: <a href="https://blog.wplay.co/">'
                "https://instagram.com/wplay.co?igshid=abc</a></li>"
                '<li>Facebook: <a href="https://www.facebook.com/wplayco">'
                "https://www.facebook.com/wplayco</a></li></ul>"
                '<div>Correo: <a href="http://ayuda@wplay.co">'
                "ayuda@wplay.co</a></div>"
            ),
        },
        {
            "row_number": 2,
            "company": "Corredor Empresarial S.A",
            "website_text": "Betplay.com.co",
            "website_href": "https://betplay.com.co/#!/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305732))}">'
                "Contrato 1876&nbsp;- Corredor Empresarial</a>"
            ),
            "contract_text": "Contrato 1876 - Corredor Empresarial",
            "contact_html": (
                '<p>Correo electrónico: <a href="mailto:ayuda@betplay.co">'
                "ayuda@betplay.co</a><br>Teléfono servicio al cliente: "
                "01 8000 975802<br>Chat servicio al cliente: "
                '<a href="https://betplay.com.co/">https://bit.ly/2EuG6Jq</a></p>'
                '<p>Redes Sociales:</p><ul><li>Facebook: '
                '<a href="https://www.facebook.com/BetPlayCO">Facebook</a>'
                "</li></ul>"
            ),
        },
        {
            "row_number": 3,
            "company": "Colbet S.A.S.",
            "website_text": "Betsson.co",
            "website_href": "https://www.betsson.co/",
            "contract_html": (
                f'<strong><a href="{_escape_amp(_contract_url(305734))}">'
                "Contrato 1895&nbsp;-B</a></strong>"
                f'<a href="{_escape_amp(_contract_url(305734))}">etsson</a>'
            ),
            "contract_text": "Contrato 1895 -Betsson",
            "contact_html": (
                '<div>Página principal: <a href="http://www.betsson.co/">'
                "www.betsson.co</a></div>"
                "<div>Línea de atención en Bogotá +57 (1) 651 5999<br>"
                'Correo electrónico: <a href="mailto:support@betsson.co">'
                "support@betsson.co</a><br>Live chat: "
                '<a href="https://bml-co.custhelp.com/app/chat/betsson/form">'
                "https://bml-co.custhelp.com/app/chat/betsson/form</a></div>"
            ),
        },
        {
            "row_number": 4,
            "company": "E Total Gaming S.A.S.",
            "website_text": "Zamba.co",
            "website_href": "https://www.zamba.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305733))}">'
                "Contrato 1894 - E Total Gaming</a>"
            ),
            "contract_text": "Contrato 1894 - E Total Gaming",
            "contact_html": (
                '<p>Sitio web Oficial: <a href="http://www.zamba.co">'
                "www.zamba.co</a><br>Correo Electrónico: "
                '<a href="http://soporte@etotalgaming.co">'
                "soporte@etotalgaming.co</a></p>"
            ),
        },
        {
            "row_number": 5,
            "company": "Codere Online Colombia S.A.S.",
            "website_text": "Codere.com.co",
            "website_href": "http://www.codere.com.co",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305741))}">'
                "Contrato 2218 - Codere</a>"
            ),
            "contract_text": "Contrato 2218 - Codere",
            "contact_html": (
                '<div>Correo: <a href="mailto:apuestas@codere.com">'
                "apuestas@codere.com</a></div>"
                "<div>Teléfono: 01 – 8000 – 975827</div>"
                "<div>WhatsApp: +57 320 789 7078 - Link: "
                '<a href="https://bit.ly/WappCol">https://bit.ly/WappCol</a></div>'
                '<div>Instagram: <a href="https://www.instagram.com/codereco/">'
                "https://www.instagram.com/codereco/</a></div>"
            ),
        },
        {
            "row_number": 6,
            "company": "Luckia Colombia S.A.S.",
            "website_text": "Luckia.co",
            "website_href": "https://www.luckia.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305735))}">'
                "Contrato 1932&nbsp;- Luckia Colombia S.A.S</a>"
            ),
            "contract_text": "Contrato 1932 - Luckia Colombia S.A.S",
            "contact_html": (
                '<div>Correo electrónico: <a href="mailto:clientes@co.luckia.com">'
                "clientes@co.luckia.com</a><br>Línea de atención nacional: "
                "018000945000<br>Chat en Vivo desde "
                '<a href="http://www.luckia.co/">www.luckia.co</a></div>'
            ),
        },
        {
            "row_number": 7,
            "company": "Sportium Apuestas Colombia S.A.S.",
            "website_text": "Sportium.com.co",
            "website_href": "https://sports.sportium.com.co/#/home?_k=bffexx",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305736))}">'
                "Contrato 1942&nbsp;- Sportium Apuestas Colombia S.A.S</a>"
            ),
            "contract_text": "Contrato 1942 - Sportium Apuestas Colombia S.A.S",
            "contact_html": (
                '<div>Chat/Formulario de contacto '
                "https://www.sportium.com.co/info/atencion-al-cliente.html#"
                " Correo: ayuda@sportium.com.co Teléfonos: (601) 3826744 o "
                "(601) 3819617</div>"
            ),
        },
        {
            "row_number": 8,
            "company": "Rush Street Interactive Colombia S.A.S.",
            "website_text": "Rushbet.co",
            "website_href": "https://www.rushbet.co/?page=get-started",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305737))}">'
                "Contrato 1972&nbsp;- Rush Street Interactive Colombia S.A.S</a>"
            ),
            "contract_text": (
                "Contrato 1972 - Rush Street Interactive Colombia S.A.S"
            ),
            "contact_html": (
                "<div>Correo Electrónico: "
                '<a href="https://rushbet.zendesk.com/hc/es">'
                "https://rushbet.zendesk.com/hc/es</a></div>"
            ),
        },
        {
            "row_number": 9,
            "company": "Teclino S.A.S",
            "website_text": "rivalo.co",
            "website_href": "https://www.rivalo.co/es/sportsbook",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305738))}">'
                "Contrato 1997&nbsp;-&nbsp;Teclino S.A.S</a>"
            ),
            "contract_text": "Contrato 1997 - Teclino S.A.S",
            "contact_html": (
                '<div>Empresa: Teclino S.A.S. Nombre Comercial: RIVALO '
                'Página web: <a href="https://www.rivalo.co">'
                "https://www.rivalo.co</a> Canal Email: soporte@rivalo.co "
                "Teléfono: +57 601-328-9028</div>"
            ),
        },
        {
            "row_number": 10,
            "company": "Games and Betting S.A.S",
            "website_text": "Yajuego.co",
            "website_href": "https://sports.yajuego.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305744))}">'
                "Contrato 2240 -Games and Betting S.A.S</a>"
            ),
            "contract_text": "Contrato 2240 -Games and Betting S.A.S",
            "contact_html": (
                '<div>Canal Chat en vivo: <a href="http://www.yajuego.co">'
                "www.yajuego.co</a> Canal Email: ayuda@yajuego.co "
                "Formulario PQR: "
                '<a href="http://pqr.yajuego.co/">http://pqr.yajuego.co/</a>'
                "</div>"
            ),
        },
        {
            "row_number": 11,
            "company": "Bwin Latam S.A.S.",
            "website_text": "Bwin",
            "website_href": "https://sports.bwin.co/es/sports",
            "contract_html": (
                f'<strong><a href="{_escape_amp(_contract_url(305743))}">'
                "Contrato 2229 - Bwin</a>"
                f'<a href="{_escape_amp(_contract_url(305743))}">'
                "&nbsp;S.A.S</a></strong>"
            ),
            "contract_text": "Contrato 2229 - Bwin S.A.S",
            "contact_html": (
                '<div>Chat soporte en vivo: <a href="https://sports.bwin.co/es/sports">'
                "https://sports.bwin.co/es/sports</a></div>"
                '<div>Correo electronico: <a href="mailto:Soporte@bwin.co">'
                "Soporte@bwin.co</a></div>"
            ),
        },
        {
            "row_number": 12,
            "company": "Stake Colombia S.A.S",
            "website_text": "Stake",
            "website_href": "https://stake.com.co/es/bienvenida",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305742))}">'
                "Contrato 2226 - Stake&nbsp;Colombia S.A.S</a>"
            ),
            "contract_text": "Contrato 2226 - Stake Colombia S.A.S",
            "contact_html": (
                '<div>Correo Electrónico: soporte@stake.com.co '
                "URL del sitio web: stake.com.co</div>"
            ),
        },
        {
            "row_number": 13,
            "company": "Kaizen Gaming Colombia S.A.S",
            "website_text": "Betano",
            "website_href": "http://www.betano.co",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(305750))}">'
                "Contrato 2104 - Kaizen&nbsp;Gaming Colombia S.A.S</a>"
            ),
            "contract_text": "Contrato 2104 - Kaizen Gaming Colombia S.A.S",
            "contact_html": (
                "<div>URL del sitio web: www.betano.co "
                "Información de servicio al cliente: ayuda@betano.co</div>"
            ),
        },
        {
            "row_number": 14,
            "company": "GLOBAL VITXO S.A.S.",
            "website_text": "mryoker.co",
            "website_href": "https://mryoker.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(306445))}">'
                "Contrato C2261</a>"
            ),
            "contract_text": "Contrato C2261",
            "contact_html": (
                '<div>URL del sitio web: <a href="https://www.mryoker.co">'
                "www.mryoker.co</a> Redes sociales: Instagram: @mryokerco "
                "TikTok: @mryokerco Facebook: @mryokerco</div>"
            ),
        },
        {
            "row_number": 15,
            "company": "BEXT",
            "website_text": "bext.co",
            "website_href": "https://bext.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(312135))}">'
                "Contrato C2293</a>"
            ),
            "contract_text": "Contrato C2293",
            "contact_html": (
                "<div>Canales de atención al usuario Correo electrónico de "
                'atención al usuario: <a href="mailto:soporte@bext.co">'
                "soporte@bext.co</a> Chat en vivo. Página web oficial: "
                '<a href="https://bext.co/">https://bext.co/</a> Redes '
                "sociales oficiales Instagram: "
                '<a href="https://www.instagram.com/bext.co">'
                "https://www.instagram.com/bext.co</a> Facebook: "
                '<a href="https://www.facebook.com/Bextonline.co/">'
                "https://www.facebook.com/Bextonline.co/</a> Blog: "
                '<a href="https://bext.co/es/blog/">'
                "https://bext.co/es/blog/</a></div>"
            ),
        },
    ]


def _page_html(
    rows=None,
    *,
    visits=326031,
    publication="14/06/2018",
    modified="18/12/2026",
    radicado="20211000385571",
    comment="",
):
    rows = _live_rows() if rows is None else rows
    row_html = []
    for row in rows:
        contract_html = row.get("contract_html")
        if contract_html is None:
            contract_url = row.get(
                "contract_url", _contract_url(row.get("file_id", 305740))
            )
            contract_html = (
                f'<a href="{_escape_amp(contract_url)}">'
                f'{row["contract_text"]}</a>'
            )
        website_href = row.get("website_href", "https://example.co/")
        website_text = row.get("website_text", "example.co")
        row_html.append(
            f'<tr><td>{row["row_number"]}.</td>'
            f'<td><strong>{row["company"]}</strong></td>'
            f'<td><a href="{website_href}">{website_text}</a>&nbsp;</td>'
            f'<td><strong>{contract_html}</strong></td>'
            f'<td>{row["contact_html"]}</td></tr>'
        )
    return (
        "<!DOCTYPE html><html lang='es'><head>"
        "<title>Operadores de Juegos Online Autorizados por Coljuegos</title>"
        "<meta name='description' content='Operadores de Juegos Online Autorizados por Coljuegos'>"
        "<meta property='og:url' content='https://www.coljuegos.gov.co/publicaciones/301841/juegosonline/'>"
        "</head><body>"
        f"{comment}"
        "<h1>Operadores de Juegos Online Autorizados por Coljuegos</h1>"
        "<table class='table table-responsive'><thead><tr>"
        "<th>&nbsp;</th><th><strong>Empresa</strong></th>"
        "<th><strong>Sitio Web</strong></th><th><strong>Contrato</strong></th>"
        "<th><strong>L&iacute;nea de atenci&oacute;n</strong></th>"
        "</tr></thead><tbody>"
        + "".join(row_html)
        + "</tbody></table>"
        f"<div class='info301841 text-right'>Número de visitas a esta página {visits} "
        f"<br> Fecha de publicación {publication} "
        f"<br> Última modificación {modified} "
        f"<br> Radicado N° {radicado}</div>"
        "</body></html>"
    )


def _payload(html=None, *, metadata_only_change=True, rows=None, **kwargs):
    html = _page_html(rows, **kwargs) if html is None else html
    return {
        "source_url": COLOMBIA_COLJUEGOS_URL,
        "retrieved_at": "2026-12-26T11:59:00+00:00",
        "page": {
            "url": COLOMBIA_COLJUEGOS_URL,
            "html": html,
            "http_status": 200,
        },
        "requests": [{
            "kind": "source_page",
            "url": COLOMBIA_COLJUEGOS_URL,
            "status": "ok",
            "http_status": 200,
        }],
    }


class ColombiaHtmlParsingTests(unittest.TestCase):
    def test_parse_live_table_preserves_exceptions_and_normalizes_websites(self):
        page = parse_colombia_operators_html(_page_html())
        self.assertEqual(page["entry_count"], 15)
        self.assertEqual(page["title"], "Operadores de Juegos Online Autorizados por Coljuegos")
        self.assertEqual(page["publication_date"], "2018-06-14")
        self.assertEqual(page["last_modified_date"], "2026-12-18")
        self.assertEqual(page["radicado"], "20211000385571")
        self.assertEqual(page["visit_count"], 326031)
        self.assertEqual(page["warnings"], [])
        by_holder = {row["operator_name"]: row for row in page["operators"]}
        self.assertEqual(by_holder["BEXT"]["contract_number"], "C2293")
        self.assertEqual(by_holder["BEXT"]["raw_contract_text"], "Contrato C2293")
        self.assertEqual(by_holder["BEXT"]["contract_document_url"], _contract_url(312135).replace("&", "&"))
        self.assertEqual(
            by_holder["GLOBAL VITXO S.A.S."]["contract_number"], "C2261"
        )
        self.assertEqual(
            [w["domain"] for w in by_holder["GLOBAL VITXO S.A.S."]["websites"]],
            ["mryoker.co"],
        )
        colbet = by_holder["Colbet S.A.S."]
        self.assertEqual(colbet["contract_number"], "1895")
        self.assertEqual(colbet["contract_anchor_texts"], ["Contrato 1895 -B", "etsson"])
        self.assertEqual(colbet["raw_contract_text"], "Contrato 1895 -Betsson")
        self.assertEqual(len(colbet["contract_document_urls"]), 1)
        self.assertEqual(
            colbet["contract_document_url"],
            _contract_url(305734),
        )
        bwin = by_holder["Bwin Latam S.A.S."]
        self.assertEqual(bwin["contract_number"], "2229")
        self.assertEqual(
            bwin["contract_anchor_texts"], ["Contrato 2229 - Bwin", "S.A.S"]
        )
        self.assertEqual(bwin["raw_contract_text"], "Contrato 2229 - Bwin S.A.S")
        games = by_holder["Games and Betting S.A.S"]
        self.assertEqual(games["contract_number"], "2240")
        self.assertEqual(
            games["raw_contract_text"],
            "Contrato 2240 -Games and Betting S.A.S",
        )
        rush = by_holder["Rush Street Interactive Colombia S.A.S."]
        self.assertEqual(
            rush["websites"][0]["url"],
            "https://www.rushbet.co/?page=get-started",
        )
        self.assertEqual(rush["websites"][0]["domain"], "rushbet.co")
        self.assertEqual(rush["websites"][0]["subdomain"], "www")
        self.assertEqual(rush["websites"][0]["query"], "page=get-started")
        sportium = by_holder["Sportium Apuestas Colombia S.A.S."]
        self.assertEqual(
            sportium["websites"][0]["host"], "sports.sportium.com.co"
        )
        self.assertEqual(
            sportium["websites"][0]["domain"], "sports.sportium.com.co"
        )
        self.assertEqual(sportium["websites"][0]["subdomain"], "")
        self.assertEqual(
            sportium["websites"][0]["fragment"], "/home?_k=bffexx"
        )
        betplay = by_holder["Corredor Empresarial S.A"]
        self.assertEqual(betplay["websites"][0]["fragment"], "!/")
        kaizen = by_holder["Kaizen Gaming Colombia S.A.S"]
        self.assertEqual(kaizen["websites"][0]["scheme"], "http")
        self.assertEqual(kaizen["websites"][0]["domain"], "betano.co")
        # Contact links are preserved separately and never become licensed websites.
        wplay = by_holder["Aquila Global Group S.A.S."]
        self.assertEqual(
            [w["domain"] for w in wplay["websites"]], ["wplay.co"]
        )
        self.assertEqual(wplay["contact_emails"], ["ayuda@wplay.co"])
        classes = {link["classification"] for link in wplay["contact_links"]}
        self.assertIn("blog", classes)
        self.assertIn("social", classes)
        self.assertIn("email", classes)
        self.assertIn("official_website", classes)
        self.assertFalse(any(
            "facebook" in w["url"] or "instagram" in w["url"]
            for row in page["operators"] for w in row["websites"]
        ))
        bext = by_holder["BEXT"]
        self.assertEqual(bext["contact_emails"], ["soporte@bext.co"])
        self.assertEqual(
            {link["classification"] for link in bext["contact_links"]},
            {"email", "official_website", "social", "blog"},
        )
        self.assertEqual(
            [w["domain"] for w in bext["websites"]], ["bext.co"]
        )

    def test_parse_website_filters_and_warnings(self):
        rows = [{
            "row_number": 1,
            "company": "Social Only S.A.S.",
            "website_text": "Facebook",
            "website_href": "https://www.facebook.com/example",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(1))}">'
                "Contrato 100 - Social Only</a>"
            ),
            "contract_text": "Contrato 100 - Social Only",
            "contact_html": "<div>Correo: ayuda@example.co</div>",
        }, {
            "row_number": 2,
            "company": "Multi Site S.A.S.",
            "website_text": "Multi",
            "website_href": "https://www.multi.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(2))}">'
                "Contrato 101 - Multi Site</a>"
            ),
            "contract_text": "Contrato 101 - Multi Site",
            "contact_html": "<div>Chat: https://multi.co/chat</div>",
            "extra_website_html": (
                ' <a href="https://sports.multi.co/es">sports.multi.co</a>'
            ),
        }]
        html = _page_html(rows)
        # Add a second website anchor to row 2.
        html = html.replace(
            '<a href="https://www.multi.co/">Multi</a>&nbsp;',
            '<a href="https://www.multi.co/">Multi</a> '
            '<a href="https://sports.multi.co/es">sports.multi.co</a>&nbsp;',
        )
        page = parse_colombia_operators_html(html)
        social = page["operators"][0]
        self.assertEqual(social["websites"], [])
        self.assertEqual(social["website_status"], "excluded_non_website_links")
        self.assertEqual(social["excluded_website_links"][0]["reason"], "social")
        self.assertIn("no_licensed_website", social["review_reasons"])
        self.assertTrue(any(
            warning.startswith("excluded_non_website_link:")
            for warning in social["warnings"]
        ))
        multi = page["operators"][1]
        self.assertEqual(len(multi["websites"]), 2)
        self.assertEqual(
            [item["domain"] for item in multi["websites"]],
            ["multi.co", "sports.multi.co"],
        )
        self.assertEqual(multi["websites"][1]["host"], "sports.multi.co")
        self.assertEqual(multi["websites"][1]["subdomain"], "")
        self.assertEqual(multi["websites"][1]["path"], "/es")

        invalid_html = _page_html([{
            "row_number": 1,
            "company": "Broken S.A.S.",
            "website_text": "not a website",
            "website_href": "mailto:not-a-site",
            "contract_html": (
                f'<a href="https://evil.example/contract">Contrato ???</a>'
            ),
            "contract_text": "Contrato ???",
            "contact_html": "",
        }])
        invalid_page = parse_colombia_operators_html(invalid_html)
        broken = invalid_page["operators"][0]
        self.assertEqual(broken["websites"], [])
        self.assertEqual(broken["website_status"], "invalid_websites")
        self.assertIn("invalid_website_value", {
            reason for reason in broken["review_reasons"]
        })
        self.assertIn("missing_contract_number", broken["review_reasons"])
        self.assertIn("unexpected_contract_document_host", broken["review_reasons"])
        self.assertIn("missing_contact_details", broken["review_reasons"])

    def test_parse_errors_and_challenge_detection(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_operators_html("")
        self.assertIn("empty_page:operator_page", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_operators_html("<title>Just a moment...</title>")
        self.assertIn("challenge_detected:operator_page", str(ctx.exception))
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_operators_html("<html><body>no table</body></html>")
        self.assertIn("unexpected_page:operator_page", str(ctx.exception))
        empty_table = (
            "<table><tr><th>Empresa</th><th>Sitio Web</th><th>Contrato</th>"
            "<th>Línea de atención</th></tr></table>"
        )
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_operators_html(empty_table)
        self.assertIn("empty_table:operator_page", str(ctx.exception))


class ColombiaSourceAndIndexTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_colombia_register_payload(payload or _payload(), now=NOW)

    def test_source_payload_and_index_shape(self):
        source = parse_colombia_source_payload(_payload(), now=NOW)
        self.assertEqual(source["retrieved_at"], "2026-12-26T11:59:00+00:00")
        self.assertEqual(source["entry_count"], 15)
        self.assertEqual(source["operator_count"], 15)
        doc = source["documents"]["operator_page"]
        self.assertEqual(doc["kind"], "operator_page")
        self.assertTrue(doc["present"])
        self.assertEqual(doc["url"], COLOMBIA_COLJUEGOS_URL)
        self.assertEqual(doc["publication_date"], "2018-06-14")
        self.assertEqual(doc["last_modified_date"], "2026-12-18")
        self.assertEqual(doc["radicado"], "20211000385571")
        self.assertEqual(doc["visit_count"], 326031)
        self.assertEqual(doc["http_status"], 200)
        self.assertTrue(doc["data_sha256"])

        index = self._index()
        self.assertEqual(index["schema"], "colombia_register/1")
        self.assertEqual(index["source_id"], SOURCE_ID)
        self.assertEqual(index["source_code"], "CO")
        self.assertEqual(index["counts"]["operators"], 15)
        self.assertEqual(index["counts"]["licences"], 15)
        self.assertEqual(index["counts"]["licence_domains"], 15)
        self.assertEqual(index["counts"]["unique_domains"], 15)
        self.assertEqual(index["counts"]["contract_documents"], 15)
        self.assertEqual(index["counts"]["licences_without_website"], 0)
        self.assertEqual(index["counts"]["licences_with_contract_number"], 15)
        self.assertEqual(index["tables"]["operator_page"]["entry_count"], 15)
        self.assertTrue(index["filter"]["applied"])
        self.assertEqual(index["filter"]["raw_operator_entries"], 15)
        self.assertEqual(
            index["filter"]["included_scope"],
            ["coljuegos_online_gambling_concessions"],
        )
        self.assertEqual(validate_colombia_register(index), [])
        bext = next(
            item for item in index["licences"]
            if item["holder_name"] == "BEXT"
        )
        self.assertEqual(bext["contract_number"], "C2293")
        self.assertEqual(bext["license_number"], "C2293")
        self.assertEqual(bext["contract_document_url"], _contract_url(312135))
        self.assertEqual(bext["source_row_index"], 15)
        self.assertEqual(bext["websites"][0]["domain"], "bext.co")
        self.assertEqual(bext["contact_emails"], ["soporte@bext.co"])
        self.assertIn("contact_links", bext)
        domain = next(row for row in index["domains"] if row["domain"] == "bext.co")
        self.assertEqual(domain["operator_names"], ["BEXT"])
        self.assertEqual(domain["licence_count"], 1)
        text = render_colombia_register_text(index)
        self.assertIn("Coljuegos Colombia", text)
        self.assertIn("C2293", text)
        self.assertIn("BEXT", text)
        self.assertIn("mryoker.co", text)

    def test_multiple_websites_and_shared_domains_aggregate(self):
        rows = [{
            "row_number": 1,
            "company": "Shared One S.A.S.",
            "website_text": "Shared",
            "website_href": "https://www.shared.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(10))}">'
                "Contrato 300 - Shared One</a>"
            ),
            "contract_text": "Contrato 300 - Shared One",
            "contact_html": "<div>Correo: one@shared.co</div>",
        }, {
            "row_number": 2,
            "company": "Shared Two S.A.S.",
            "website_text": "Shared",
            "website_href": "https://shared.co/login",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(11))}">'
                "Contrato 301 - Shared Two</a>"
            ),
            "contract_text": "Contrato 301 - Shared Two",
            "contact_html": "<div>Correo: two@shared.co</div>",
        }]
        html = _page_html(rows)
        html = html.replace(
            '<a href="https://www.shared.co/">Shared</a>&nbsp;',
            '<a href="https://www.shared.co/">Shared</a> '
            '<a href="https://shared.co/promo">shared.co/promo</a>&nbsp;',
        )
        index = self._index(_payload(html))
        self.assertEqual(index["counts"]["operators"], 2)
        self.assertEqual(index["counts"]["licences"], 2)
        self.assertEqual(index["counts"]["licence_domains"], 3)
        self.assertEqual(index["counts"]["unique_domains"], 1)
        self.assertEqual(index["counts"]["domains_with_multiple_operators"], 1)
        self.assertEqual(index["counts"]["licences_with_multiple_websites"], 1)
        self.assertEqual(index["counts"]["operators_with_multiple_websites"], 1)
        shared = index["domains"][0]
        self.assertEqual(shared["domain"], "shared.co")
        self.assertEqual(shared["hosts"], [
            "shared.co", "www.shared.co"
        ])
        self.assertEqual(shared["operator_count"], 2)
        self.assertEqual(shared["licence_count"], 2)
        self.assertEqual(shared["link_count"], 3)
        self.assertTrue(shared["is_multi_operator"])
        self.assertTrue(shared["is_multi_licence"])
        self.assertEqual(shared["contract_numbers"], ["300", "301"])
        self.assertEqual(validate_colombia_register(index), [])

    def test_content_hash_ignores_cosmetics_order_and_metadata(self):
        source = parse_colombia_source_payload(_payload(), now=NOW)
        first_hash, components = compute_colombia_content_hash(source)
        self.assertEqual(len(first_hash), 64)
        self.assertEqual(set(components), {"documents", "scope", "operators"})
        rows = list(reversed(_live_rows()))
        cosmetic_payload = _payload(
            rows=rows,
            visits=999999,
            publication="01/01/2020",
            modified="31/12/2026",
            radicado="999",
            comment="<!-- cosmetic wrapper -->",
        )
        second_source = parse_colombia_source_payload(cosmetic_payload, now=NOW)
        second_hash, second_components = compute_colombia_content_hash(second_source)
        self.assertEqual(second_hash, first_hash)
        self.assertEqual(second_components, components)

        split_rows = _live_rows()
        split_rows[2]["contract_html"] = (
            f'<a href="{_escape_amp(_contract_url(305734))}">'
            "Contrato 1895 -Betsson</a>"
        )
        split_source = parse_colombia_source_payload(
            _payload(rows=split_rows), now=NOW
        )
        split_hash, _ = compute_colombia_content_hash(split_source)
        self.assertEqual(split_hash, first_hash)
        self.assertEqual(
            parse_colombia_operators_html(_page_html(split_rows))["operators"][2][
                "contract_anchor_texts"
            ],
            ["Contrato 1895 -Betsson"],
        )

        changed_rows = _live_rows()
        changed_rows[0]["website_href"] = "https://new-wplay.co/"
        changed_payload = _payload(rows=changed_rows)
        third_hash, third_components = compute_colombia_content_hash(
            parse_colombia_source_payload(changed_payload, now=NOW)
        )
        self.assertNotEqual(third_hash, first_hash)
        self.assertNotEqual(third_components["operators"], components["operators"])
        self.assertEqual(third_components["documents"], components["documents"])

        added_rows = _live_rows()
        added_rows.append({
            "row_number": 16,
            "company": "New Operator S.A.S.",
            "website_text": "new.co",
            "website_href": "https://new.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(999999))}">'
                "Contrato 9999 - New Operator</a>"
            ),
            "contract_text": "Contrato 9999 - New Operator",
            "contact_html": "<div>Correo: hola@new.co</div>",
        })
        added_hash, added_components = compute_colombia_content_hash(
            parse_colombia_source_payload(_payload(rows=added_rows), now=NOW)
        )
        self.assertNotEqual(added_hash, first_hash)
        self.assertNotEqual(added_components["documents"], components["documents"])
        self.assertNotEqual(added_components["operators"], components["operators"])

    def test_payload_errors_and_index_build_errors(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_source_payload(
                {"source_url": COLOMBIA_COLJUEGOS_URL}, now=NOW
            )
        self.assertIn("missing_page:operator_page", str(ctx.exception))
        spoof_payload = _payload()
        spoof_payload["page"]["url"] = "https://spoof.example/colombia"
        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_source_payload(spoof_payload, now=NOW)
        self.assertIn("unexpected_page_host:operator_page:spoof.example", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            parse_colombia_source_payload(
                {"source_url": COLOMBIA_COLJUEGOS_URL, "html": "<html>hello</html>"},
                now=NOW,
            )
        self.assertIn("unexpected_page:operator_page", str(ctx.exception))

        duplicate_source = parse_colombia_source_payload(_payload(rows=[{
            "row_number": 1,
            "company": "Duplicate S.A.S.",
            "website_text": "dup.co",
            "website_href": "https://dup.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(20))}">'
                "Contrato 400 - Duplicate</a>"
            ),
            "contract_text": "Contrato 400 - Duplicate",
            "contact_html": "<div>Correo: dup@dup.co</div>",
        }]), now=NOW)
        duplicate_source["operators"] = list(duplicate_source["operators"]) * 2
        with self.assertRaises(ValidationError) as ctx:
            build_colombia_index(duplicate_source)
        self.assertIn("duplicate_identifier:licences:", str(ctx.exception))

        empty_index = copy.deepcopy(self._index())
        empty_index["operators"] = []
        empty_index["licences"] = []
        empty_index["licence_domains"] = []
        empty_index["domains"] = []
        empty_index["counts"]["operators"] = 0
        with self.assertRaises(ValidationError) as ctx:
            validate_colombia_register(empty_index)
        self.assertIn("empty_index:operators", str(ctx.exception))


class ColombiaValidationTests(unittest.TestCase):
    def _index(self, payload=None):
        return parse_colombia_register_payload(payload or _payload(), now=NOW)

    def test_validate_rejects_corrupt_index(self):
        cases = []

        def add(mutator, expected):
            candidate = self._index()
            mutator(candidate)
            cases.append((candidate, expected))

        add(lambda index: index["counts"].__setitem__("unique_domains", 99),
            "count_mismatch:unique_domains")
        add(lambda index: index["tables"]["operator_page"].__setitem__("present", False),
            "missing_required_page:operator_page")
        add(lambda index: index["filter"].__setitem__("applied", False),
            "missing_filter_metadata")
        add(lambda index: index["filter"].__setitem__("included_scope", []),
            "invalid_filter_included_scope")
        add(lambda index: index["filter"].__setitem__("excluded_scope", []),
            "invalid_filter_excluded_scope")
        add(lambda index: index["filter"].__setitem__("included_operator_entries", 99),
            "entry_count_mismatch:filter")
        add(lambda index: index["filter"].__setitem__("included_operator_count", 99),
            "operator_count_mismatch:filter")
        add(lambda index: index["filter"].__setitem__("included_licence_count", 99),
            "licence_count_mismatch:filter")
        add(lambda index: index["tables"]["operator_page"].__setitem__("entry_count", 99),
            "entry_count_mismatch:operator_page")
        add(lambda index: index["licences"][0].__setitem__("status", "active"),
            "unexpected_status:licences:")
        add(lambda index: index["licences"][0].__setitem__("licence_type", "Lottery"),
            "unexpected_licence_type:licences:")
        add(lambda index: index["licences"][0].__setitem__("licence_type_key", "wrong"),
            "licence_type_key_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("license_number", "9999"),
            "contract_number_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("contract_document_url", "https://example.co/a.pdf"),
            "contract_document_url_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("websites", []),
            "website_count_mismatch:licences:")
        add(lambda index: index["licences"][0]["websites"][0].__setitem__("domain", "wrong.example"),
            "domain_mismatch:licences:")
        add(lambda index: index["licences"][0].__setitem__("contact_link_count", 99),
            "contact_link_count_mismatch:licences:")
        add(lambda index: index["operators"].append(copy.deepcopy(index["operators"][0])),
            "duplicate_identifier:operators:")
        add(lambda index: index["licences"].append(copy.deepcopy(index["licences"][0])),
            "duplicate_identifier:licences:")
        add(lambda index: index["licence_domains"][0].__setitem__("operator_id", "co-operator-missing"),
            "operator_id_mismatch:licence_domains:")
        add(lambda index: index["domains"][0].__setitem__("link_count", 99),
            "link_count_mismatch:domains:")
        add(lambda index: index["domains"][0].__setitem__("is_multi_operator", True),
            "multi_operator_flag_mismatch:domains:")
        for candidate, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(ValidationError) as ctx:
                    validate_colombia_register(candidate)
                self.assertIn(expected, str(ctx.exception))

    def test_validate_drop_ratio_and_decrease_warning(self):
        previous = self._index()
        small_rows = [{
            "row_number": 1,
            "company": "Small Fixture S.A.S.",
            "website_text": "small.co",
            "website_href": "https://small.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(50))}">'
                "Contrato 500 - Small Fixture</a>"
            ),
            "contract_text": "Contrato 500 - Small Fixture",
            "contact_html": "<div>Correo: small@small.co</div>",
        }]
        current = self._index(_payload(rows=small_rows))
        self.assertEqual(current["counts"]["operators"], 1)
        with self.assertRaises(ValidationError) as ctx:
            validate_colombia_register(current, previous, max_drop_ratio=0.2)
        self.assertIn("unusual_drop:", str(ctx.exception))
        warnings = validate_colombia_register(
            current, previous, max_drop_ratio=0.95
        )
        self.assertTrue(any(
            item.startswith("count_decreased:operators:15->1")
            for item in warnings
        ))


class ColombiaFetchTests(unittest.TestCase):
    def test_fetch_payload_requests_page_and_returns_metadata(self):
        page_html = _page_html()
        payload_bytes = page_html.encode("utf-8")
        calls = []

        def fake_http(url, *, timeout):
            calls.append(url)
            return (
                payload_bytes,
                {"content-type": "text/html; charset=utf-8"},
                200,
            )

        with mock.patch.object(
            colombia_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(colombia_register.time, "sleep") as sleep_mock:
            fetched = fetch_colombia_payload(
                timeout=5, request_delay=0.5, max_retries=1
            )
        self.assertEqual(calls, [COLOMBIA_COLJUEGOS_URL])
        sleep_mock.assert_not_called()
        self.assertEqual(len(fetched["requests"]), 1)
        self.assertEqual(fetched["requests"][0]["kind"], "source_page")
        self.assertEqual(fetched["page"]["url"], COLOMBIA_COLJUEGOS_URL)
        self.assertEqual(fetched["page"]["html"], page_html)
        self.assertEqual(
            fetched["page"]["sha256"],
            hashlib.sha256(payload_bytes).hexdigest(),
        )
        index = parse_colombia_register_payload(fetched, now=NOW)
        self.assertEqual(index["counts"]["operators"], 15)
        validate_colombia_register(index)

    def test_fetch_retries_and_rejects_bad_responses(self):
        page_bytes = _page_html().encode("utf-8")
        responses = [
            (b"", {"retry-after": "0.01"}, 429),
            (page_bytes, {"content-type": "text/html; charset=utf-8"}, 200),
        ]

        def fake_http(url, *, timeout):
            return responses.pop(0)

        sleep_calls = []
        with mock.patch.object(
            colombia_register, "_http_get_once", side_effect=fake_http
        ), mock.patch.object(
            colombia_register.time, "sleep", side_effect=sleep_calls.append
        ), contextlib.redirect_stderr(io.StringIO()):
            payload, headers, status = colombia_register._fetch_html_with_retries(
                COLOMBIA_COLJUEGOS_URL,
                timeout=5,
                max_retries=2,
                label="page:operator_page",
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload, page_bytes)
        self.assertEqual(sleep_calls, [0.01])

        with mock.patch.object(
            colombia_register,
            "_http_get_once",
            return_value=(
                b"<html><title>Just a moment...</title></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                colombia_register._fetch_html_with_retries(
                    COLOMBIA_COLJUEGOS_URL, timeout=5, max_retries=0,
                    label="page:operator_page",
                )
        self.assertIn("challenge_detected:page:operator_page", str(ctx.exception))

        with mock.patch.object(
            colombia_register,
            "_http_get_once",
            return_value=(
                b"<html>hello</html>",
                {"content-type": "application/json"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                colombia_register._fetch_html_with_retries(
                    COLOMBIA_COLJUEGOS_URL, timeout=5, max_retries=0,
                    label="page:operator_page",
                )
        self.assertIn("unexpected_content_type:page:operator_page", str(ctx.exception))

        with mock.patch.object(
            colombia_register,
            "_http_get_once",
            return_value=(b"not found", {"content-type": "text/html"}, 404),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                colombia_register._fetch_html_with_retries(
                    COLOMBIA_COLJUEGOS_URL, timeout=5, max_retries=0,
                    label="page:operator_page",
                )
        self.assertIn("http_404:page:operator_page", str(ctx.exception))

        with mock.patch.object(
            colombia_register,
            "_http_get_once",
            return_value=(
                b"<html><body>not the register</body></html>",
                {"content-type": "text/html"},
                200,
            ),
        ):
            with self.assertRaises(SourceUnavailable) as ctx:
                fetch_colombia_payload(timeout=5, max_retries=0)
        self.assertIn("invalid_page:operator_page:", str(ctx.exception))


class ColombiaPublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "colombia"

    def tearDown(self):
        self.tmp.cleanup()

    def test_refresh_publishes_snapshot_and_raw_artifacts(self):
        result = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(),
            keep_raw=True,
            now=NOW,
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["observation_count"], 1)
        self.assertEqual(result["counts"]["operators"], 15)
        self.assertEqual(result["counts"]["licences"], 15)
        self.assertEqual(result["counts"]["unique_domains"], 15)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["schema"], MANIFEST_SCHEMA)
        self.assertEqual(latest["source_id"], SOURCE_ID)
        self.assertEqual(latest["source_code"], "CO")
        self.assertEqual(latest["observation_count"], 1)
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)
        self.assertEqual(latest["first_published_at"], RETRIEVED_AT)
        self.assertEqual(latest["last_observed_at"], RETRIEVED_AT)
        self.assertEqual(latest["fetch_mode"], "payload")
        snapshot_dir = self.root / "snapshots" / result["snapshot_id"]
        self.assertTrue((snapshot_dir / "colombia_register.json").is_file())
        self.assertTrue((snapshot_dir / "colombia_register.txt").is_file())
        self.assertTrue((snapshot_dir / "manifest.json").is_file())
        self.assertTrue((snapshot_dir / "raw" / "pages" / "operator_page.html").is_file())
        raw_meta = json.loads(
            (snapshot_dir / "raw" / "page.json").read_text(encoding="utf-8")
        )
        self.assertIn("operator_page", raw_meta)
        self.assertEqual(
            raw_meta["operator_page"]["file"], "pages/operator_page.html"
        )
        index = json.loads(
            (snapshot_dir / "colombia_register.json").read_text(encoding="utf-8")
        )
        self.assertEqual(index["snapshot"]["snapshot_id"], result["snapshot_id"])
        self.assertEqual(index["counts"]["operators"], 15)
        self.assertEqual(len(index["licences"]), 15)
        self.assertIn("BEXT", (snapshot_dir / "colombia_register.txt").read_text(encoding="utf-8"))

    def test_refresh_same_canonical_content_is_idempotent(self):
        first = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        second = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(
                rows=list(reversed(_live_rows())),
                visits=42,
                modified="31/12/2026",
                comment="<!-- cosmetic -->",
            ),
            now=datetime(2026, 12, 27, 13, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["content_hash"], first["content_hash"])
        self.assertEqual(second["observation_count"], 2)
        self.assertEqual(len(list((self.root / "snapshots").iterdir())), 1)
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["observation_count"], 2)
        self.assertEqual(latest["first_published_at"], RETRIEVED_AT)
        self.assertEqual(latest["last_observed_at"], "2026-12-27T13:00:00+00:00")
        self.assertEqual(latest["retrieved_at"], RETRIEVED_AT)

    def test_refresh_changed_content_publishes_changes(self):
        first = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        changed_rows = _live_rows()
        changed_rows[0]["website_href"] = "https://new-wplay.co/"
        changed_rows[0]["contact_html"] = (
            '<div>Correo: nuevo@wplay.co Teléfono: +57 300 000 0000</div>'
        )
        changed_rows.append({
            "row_number": 16,
            "company": "New Operator S.A.S.",
            "website_text": "new.co",
            "website_href": "https://new.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(999999))}">'
                "Contrato 9999 - New Operator</a>"
            ),
            "contract_text": "Contrato 9999 - New Operator",
            "contact_html": "<div>Correo: hola@new.co</div>",
        })
        second = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(rows=changed_rows),
            now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(second["status"], "published")
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        changes = second["changes"]
        self.assertTrue(changes["has_previous"])
        self.assertEqual(changes["operators_added"], 1)
        self.assertEqual(changes["licences_added"], 1)
        self.assertEqual(changes["licences_removed"], 0)
        self.assertGreaterEqual(changes["licence_detail_change_count"], 1)
        self.assertGreaterEqual(changes["licence_website_change_count"], 1)
        self.assertGreaterEqual(changes["licence_contact_change_count"], 1)
        self.assertEqual(changes["domains_added"], ["new-wplay.co", "new.co"])
        self.assertEqual(changes["domains_removed"], ["wplay.co"])
        latest = json.loads((self.root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["previous_snapshot"], first["snapshot_id"])
        self.assertEqual(second["counts"]["operators"], 16)
        self.assertEqual(second["counts"]["licences"], 16)
        self.assertEqual(second["counts"]["unique_domains"], 16)

    def test_failures_leave_previous_snapshot_intact(self):
        first = refresh_colombia_register(
            output_root=self.root,
            payload=_payload(),
            now=NOW,
        )
        latest_before = (self.root / "latest.json").read_text(encoding="utf-8")
        small_rows = [{
            "row_number": 1,
            "company": "Small Fixture S.A.S.",
            "website_text": "small.co",
            "website_href": "https://small.co/",
            "contract_html": (
                f'<a href="{_escape_amp(_contract_url(50))}">'
                "Contrato 500 - Small Fixture</a>"
            ),
            "contract_text": "Contrato 500 - Small Fixture",
            "contact_html": "<div>Correo: small@small.co</div>",
        }]
        with self.assertRaises(ValidationError) as ctx:
            refresh_colombia_register(
                output_root=self.root,
                payload=_payload(rows=small_rows),
                now=datetime(2026, 12, 26, 13, 0, tzinfo=timezone.utc),
                max_drop_ratio=0.2,
            )
        self.assertIn("unusual_drop", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        broken = _payload()
        broken.pop("page")
        with self.assertRaises(ValidationError) as ctx:
            refresh_colombia_register(
                output_root=self.root,
                payload=broken,
                now=datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc),
            )
        self.assertIn("missing_page:operator_page", str(ctx.exception))
        self.assertEqual(
            (self.root / "latest.json").read_text(encoding="utf-8"), latest_before
        )

        def failing_fetcher():
            raise SourceUnavailable("fetch_failed:page:operator_page")

        with self.assertRaises(SourceUnavailable):
            refresh_colombia_register(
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
            json.dumps(_payload(), ensure_ascii=False), encoding="utf-8"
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
        self.assertEqual(output["counts"]["licences"], 15)

        bad_path = Path(self.tmp.name) / "bad.json"
        bad_path.write_text(
            json.dumps({"source_url": COLOMBIA_COLJUEGOS_URL}),
            encoding="utf-8",
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = main([
                "--output-root", str(self.root),
                "--payload-path", str(bad_path),
            ])
        self.assertEqual(code, 1)
        error = json.loads(stderr.getvalue())
        self.assertEqual(error["status"], "failed")


class ColombiaAdapterTests(unittest.TestCase):
    def test_adapter_matches_by_domain_and_company_name(self):
        self.assertIs(ColombiaAdapter, ColjuegosAdapter)
        self.assertIs(ColombiaAdapter, ColombiaColjuegosAdapter)
        payload = _payload()
        bext = ColombiaAdapter().collect(
            "https://www.bext.co/", [], payload=payload
        )
        self.assertEqual(bext["status"], "completed")
        self.assertEqual(bext["record_count"], 1)
        record = bext["records"][0]
        self.assertEqual(record["holder_name"], "BEXT")
        self.assertEqual(record["license_number"], "C2293")
        self.assertEqual(record["domains"], ["bext.co"])
        self.assertEqual(record["entity_match_basis"], "domain")
        self.assertEqual(
            record["metadata"]["contract_document_url"], _contract_url(312135)
        )
        self.assertEqual(
            record["metadata"]["raw_contract_text"], "Contrato C2293"
        )
        self.assertEqual(
            record["metadata"]["contact_emails"], ["soporte@bext.co"]
        )
        self.assertTrue(record["metadata"]["websites"])

        vitxo = ColombiaAdapter().collect("mryoker.co", [], html=_page_html())
        self.assertEqual(vitxo["status"], "completed")
        self.assertEqual(vitxo["records"][0]["holder_name"], "GLOBAL VITXO S.A.S.")
        self.assertEqual(vitxo["records"][0]["license_number"], "C2261")

        colbet = ColombiaAdapter().collect(
            "example.co", ["Colbet S.A.S."], payload=payload
        )
        self.assertEqual(colbet["status"], "completed")
        self.assertEqual(colbet["record_count"], 1)
        self.assertEqual(colbet["records"][0]["license_number"], "1895")
        self.assertEqual(colbet["records"][0]["entity_match_basis"], "company_name")
        self.assertIn("etsson", colbet["records"][0]["metadata"]["contract_anchor_texts"])

        no_match = ColombiaAdapter().collect(
            "not-listed.example", ["Not Listed S.A.S."], payload=payload
        )
        self.assertEqual(no_match["status"], "no_match")
        self.assertEqual(no_match["record_count"], 0)

    def test_adapter_handles_unavailable_and_parse_failures(self):
        with mock.patch(
            "Intelligence.regulatory.colombia_register.fetch_colombia_payload",
            side_effect=SourceUnavailable("fetch_failed:page:operator_page"),
        ):
            unavailable = ColombiaAdapter().collect("example.co", [])
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIn("fetch_failed", unavailable["reason"])

        broken = ColombiaAdapter().collect("example.co", [], html="<html>hello</html>")
        self.assertEqual(broken["status"], "unavailable")
        self.assertIn("unexpected_page", broken["reason"])

    def test_adapter_and_routing_authenticity(self):
        verified = source_authenticity("colombia_coljuegos", COLOMBIA_COLJUEGOS_URL)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["status"], "official_domain_verified")
        spoof = source_authenticity(
            "colombia_coljuegos", "https://spoof.example/operators"
        )
        self.assertFalse(spoof["verified"])
        self.assertEqual(spoof["status"], "source_domain_mismatch")
        self.assertIn("colombia_coljuegos", OFFICIAL_SOURCES)
        self.assertTrue(any(
            getattr(adapter, "source_id", None) == "colombia_coljuegos"
            for adapter in get_adapters()
        ))

        plan = build_regulatory_plan(
            "example.com",
            {
                "exa_research": {
                    "directions": {
                        "licenses": {
                            "content": {
                                "licenses": [{
                                    "authority": "Coljuegos",
                                    "jurisdiction": "Colombia",
                                    "license_number": "C2293",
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
        self.assertIn("colombia_coljuegos", plan["selected_source_ids"])
        plan_aliases = build_regulatory_plan(
            "example.com",
            {"exa_research": {"directions": {}}, "entity_resolution": {}},
            entity_resolution={},
            company_name="Example",
        )
        self.assertNotIn("colombia_coljuegos", plan_aliases["selected_source_ids"])


if __name__ == "__main__":
    unittest.main()
