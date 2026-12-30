"""Generated-PDF compatibility checks for the two fetchers and the asset inspector."""

from io import BytesIO

import pytest
from lumen_tools_default import managed
from pypdf import PdfWriter
from pypdf.errors import LimitReachedError
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from lumen.services import asset_inspector, web_fetch


@pytest.fixture(params=[web_fetch, managed], ids=["service", "plugin"])
def fetcher(request):
    return request.param


def pdf_bytes(pages=1, *, encrypted=False, text="hello"):
    writer = PdfWriter()
    writer.add_metadata({"/Title": "A title"})
    for index in range(pages):
        page = writer.add_blank_page(width=100, height=100)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 50 Td ({text} {index}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if encrypted:
        writer.encrypt("example")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_fetch_generated_pdf_text_metadata_and_page_limit(fetcher):
    title, text = fetcher._extract_pdf(pdf_bytes(51))
    assert title == "A title"
    assert text.startswith("hello 0")
    assert "hello 49" in text
    assert "hello 50" not in text


def test_fetch_text_length_limit(fetcher):
    _, text = fetcher._extract_pdf(pdf_bytes(2, text="a" * 26000))
    assert len(text) == fetcher._MAX_MODEL_TEXT_CHARS


@pytest.mark.parametrize("payload", [pdf_bytes(encrypted=True), pdf_bytes()[:60]], ids=["encrypted", "truncated"])
def test_fetch_bad_pdf_has_stable_error(fetcher, payload):
    with pytest.raises(fetcher.ManagedFetchError, match="PDF content could not be extracted"):
        fetcher._extract_pdf(payload)


def test_inspector_pdf_page_limit_and_errors(tmp_path):
    path = tmp_path / "test.pdf"
    path.write_bytes(pdf_bytes(2))
    assert asset_inspector._pdf(path) == {"page_count": 2}
    path.write_bytes(pdf_bytes(201))
    with pytest.raises(ValueError, match="page count exceeds limit"):
        asset_inspector._pdf(path)
    for content in (pdf_bytes(encrypted=True), pdf_bytes()[:60]):
        path.write_bytes(content)
        with pytest.raises(Exception):
            asset_inspector._pdf(path)


def nested_pdf(depth, *, cycle=False):
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    root = writer._pages.get_object()
    children = root["/Kids"]
    parent = writer._pages
    for _ in range(depth):
        node = DictionaryObject({NameObject("/Type"): NameObject("/Pages"),
                                 NameObject("/Count"): NumberObject(1),
                                 NameObject("/Kids"): ArrayObject(),
                                 NameObject("/Parent"): parent})
        ref = writer._add_object(node)
        parent.get_object()[NameObject("/Kids")] = ArrayObject([ref])
        parent = ref
    parent.get_object()[NameObject("/Kids")] = ArrayObject([writer._pages]) if cycle else children
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_deep_page_tree(fetcher, tmp_path):
    content = nested_pdf(50)
    assert fetcher._extract_pdf(content)[1] == ""
    path = tmp_path / "deep.pdf"
    path.write_bytes(content)
    assert asset_inspector._pdf(path) == {"page_count": 1}


def test_overdeep_page_tree_rejected(fetcher, tmp_path):
    content = nested_pdf(200)
    with pytest.raises(fetcher.ManagedFetchError, match="PDF content could not be extracted") as exc:
        fetcher._extract_pdf(content)
    assert isinstance(exc.value.__cause__, LimitReachedError)
    path = tmp_path / "overdeep.pdf"
    path.write_bytes(content)
    with pytest.raises(LimitReachedError):
        asset_inspector._pdf(path)


def test_cyclic_page_tree_rejected(fetcher, tmp_path):
    content = nested_pdf(3, cycle=True)
    with pytest.raises(fetcher.ManagedFetchError, match="PDF content could not be extracted"):
        fetcher._extract_pdf(content)
    path = tmp_path / "cycle.pdf"
    path.write_bytes(content)
    with pytest.raises(Exception):
        asset_inspector._pdf(path)
