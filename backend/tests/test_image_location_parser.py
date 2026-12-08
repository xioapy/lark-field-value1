from features.parameter_extraction.image_location_parser import ImageLocationParser


def test_parser_returns_path_and_audit_for_wrapped_unc_host():
    result = ImageLocationParser().parse(
        r"\\[192.168.1.240](http://192.168.1.240)\图片\SKU-1"
    )

    assert result.is_windows_path is True
    assert result.location == r"\\192.168.1.240\图片\SKU-1"
    assert result.transformations == ("repair_wrapped_unc_host",)
    assert result.error_code is None


def test_parser_preserves_standard_unc_and_marks_remote_url_unsupported():
    parser = ImageLocationParser()
    standard = parser.parse(r"\\server\share\SKU-1")
    remote = parser.parse("[图片](https://example.com/image.jpg)")

    assert standard.is_windows_path is True
    assert standard.transformations == ()
    assert remote.location_type == "url"
    assert remote.error_code == "UNSUPPORTED_REMOTE_URL"


def test_parser_decodes_file_unc_uri_but_not_raw_percent_in_windows_path():
    parser = ImageLocationParser()
    file_uri = parser.parse("file://server/share/图片%20SKU")
    raw_path = parser.parse(r"\\server\share\图片%20SKU")

    assert file_uri.location == r"\\server\share\图片 SKU"
    assert file_uri.transformations == ("decode_file_uri",)
    assert raw_path.location == r"\\server\share\图片%20SKU"
