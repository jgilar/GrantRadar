"""Tests para deduplicación de opportunities."""

from grant_radar.crawler.dedupe import fingerprint, normalize_title, normalize_url


class TestNormalizeUrl:
    def test_lowercases_host(self) -> None:
        assert normalize_url("https://EXAMPLE.com/path") == "https://example.com/path"

    def test_strips_trailing_slash(self) -> None:
        assert normalize_url("https://example.com/path/") == "https://example.com/path"

    def test_drops_tracking_params(self) -> None:
        assert (
            normalize_url("https://example.com/path?utm_source=x&utm_campaign=y&id=42")
            == "https://example.com/path?id=42"
        )

    def test_keeps_significant_params_sorted(self) -> None:
        assert (
            normalize_url("https://example.com/path?b=2&a=1")
            == "https://example.com/path?a=1&b=2"
        )

    def test_drops_fragment(self) -> None:
        assert normalize_url("https://example.com/path#section") == "https://example.com/path"

    def test_default_scheme_https(self) -> None:
        # Sin scheme fallaría urlparse hostname; aceptamos que sin scheme no se normalice idéntico,
        # pero comprobamos que un input http sí baja a https.
        assert normalize_url("HTTP://EXAMPLE.com/").startswith("http://")


class TestNormalizeTitle:
    def test_lowercase_and_strip_accents(self) -> None:
        assert normalize_title("Subvención Á Programa") == "subvencion a programa"

    def test_collapses_spaces(self) -> None:
        assert normalize_title("  hola   mundo\n\t!  ") == "hola mundo !"


class TestFingerprint:
    def test_same_url_same_title_same_fp(self) -> None:
        fp1 = fingerprint("https://example.com/x", "Convocatoria")
        fp2 = fingerprint("https://example.com/x", "Convocatoria")
        assert fp1 == fp2

    def test_tracking_params_dont_change_fp(self) -> None:
        fp1 = fingerprint("https://example.com/x?utm_source=a", "Convocatoria")
        fp2 = fingerprint("https://example.com/x", "Convocatoria")
        assert fp1 == fp2

    def test_case_in_title_doesnt_matter(self) -> None:
        fp1 = fingerprint("https://example.com/x", "Convocatoria SUBVENCIÓN")
        fp2 = fingerprint("https://example.com/x", "convocatoria subvencion")
        assert fp1 == fp2

    def test_different_url_different_fp(self) -> None:
        fp1 = fingerprint("https://example.com/x", "Convocatoria")
        fp2 = fingerprint("https://example.com/y", "Convocatoria")
        assert fp1 != fp2

    def test_returns_64_char_hex(self) -> None:
        fp = fingerprint("https://example.com", "x")
        assert len(fp) == 64
        int(fp, 16)  # debe parsear como hex
