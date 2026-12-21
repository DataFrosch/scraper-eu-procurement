"""
Tests for portals/ted/portal.py — TED Europa download and import logic.
"""

import tarfile
import tempfile
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from click.testing import CliRunner
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from awards.db import get_imported_package_numbers, try_scraper_lock
from awards.main import cli
from awards.portals.ted import (
    download_package,
    get_package_files,
    get_downloaded_packages,
    get_package_number,
    download_year,
    import_year,
)
from awards.models import Base
from awards.portals.ted import portal

AWARD_XML = Path(__file__).parent / "fixtures" / "eforms_ubl_2025.xml"
TEST_DATABASE_URL = "postgresql://awards:awards@localhost:5433/awards_test"


@pytest.fixture
def temp_data_dir():
    """Create a temporary directory for test data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def test_db():
    """Create a PostgreSQL test database with fresh tables for each test."""
    engine = create_engine(TEST_DATABASE_URL, echo=False)
    with engine.connect() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        conn.commit()
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

    with (
        patch("awards.db.engine", engine),
        patch("awards.db.SessionLocal", SessionLocal),
    ):
        yield engine

    engine.dispose()


class TestDownloadPackage:
    """Tests for download_package function."""

    def test_existing_files_skipped(self, temp_data_dir):
        """Test that existing files are skipped without download."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        # Create existing XML files
        xml_file = extract_dir / "test.xml"
        xml_file.write_text("<test/>")

        with patch("requests.get") as mock_get:
            result = download_package(package_number, temp_data_dir)

            # Should not make HTTP request
            mock_get.assert_not_called()
            assert result is True

    def test_download_and_extract_tar_gz(self, temp_data_dir):
        """Test downloading and extracting tar.gz archive."""
        package_number = 202400001

        # Create a mock tar.gz archive with actual content
        tar_path = temp_data_dir / "test.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            # Create a temporary XML file to add
            xml_file = temp_data_dir / "temp_test.xml"
            xml_file.write_text("<test/>")
            tar.add(xml_file, arcname="test.xml")
            xml_file.unlink()

        tar_data = tar_path.read_bytes()
        tar_path.unlink()

        # Mock HTTP response
        mock_response = Mock()
        mock_response.content = tar_data
        mock_response.raise_for_status = Mock()

        with patch("requests.get", return_value=mock_response):
            result = download_package(package_number, temp_data_dir)

            assert result is True

            # Verify files were extracted
            files = get_package_files(package_number, temp_data_dir)
            assert len(files) == 1
            assert files[0].name == "test.xml"

            # Archive should be cleaned up
            archive_path = temp_data_dir / "202400001.tar.gz"
            assert not archive_path.exists()

    def test_404_returns_false(self, temp_data_dir):
        """Test that 404 returns False."""
        package_number = 202400001
        mock_response = Mock()
        mock_response.status_code = 404
        mock_response.raise_for_status.side_effect = requests.HTTPError(
            response=mock_response
        )

        with patch("requests.get", return_value=mock_response):
            result = download_package(package_number, temp_data_dir)
            assert result is False

    def test_http_error_raises_exception(self, temp_data_dir):
        """Test that non-404 HTTP errors are properly raised."""
        package_number = 202400001

        mock_response = Mock()
        mock_response.raise_for_status.side_effect = Exception("500 Server Error")

        with patch("requests.get", return_value=mock_response):
            with pytest.raises(Exception, match="500 Server Error"):
                download_package(package_number, temp_data_dir)

    def test_partial_extraction_failure_leaves_no_output_and_retries(
        self, temp_data_dir
    ):
        """Test that failed extraction publishes nothing and a retry succeeds."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        tar_path = temp_data_dir / "test.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            xml_file = temp_data_dir / "temp_test.xml"
            xml_file.write_text("<test/>")
            tar.add(xml_file, arcname="test.xml")
            xml_file.unlink()
        tar_data = tar_path.read_bytes()
        tar_path.unlink()

        mock_response = Mock()
        mock_response.content = tar_data
        mock_response.raise_for_status = Mock()

        original_extractall = tarfile.TarFile.extractall
        calls = {"count": 0}

        def flaky_extractall(self_tar, path, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                (Path(path) / "partial.xml").write_text("<partial/>")
                raise tarfile.TarError("Simulated partial extraction failure")
            return original_extractall(self_tar, path, *args, **kwargs)

        with (
            patch("requests.get", return_value=mock_response) as mock_get,
            patch.object(tarfile.TarFile, "extractall", flaky_extractall),
        ):
            with pytest.raises(
                tarfile.TarError, match="Simulated partial extraction failure"
            ):
                download_package(package_number, temp_data_dir)

            # No partial output in the final location or staging/archive leftovers
            assert list(extract_dir.iterdir()) == []
            assert get_package_files(package_number, temp_data_dir) is None
            assert [p.name for p in temp_data_dir.iterdir()] == ["202400001"]

            # Retry downloads and extracts the complete package
            assert download_package(package_number, temp_data_dir) is True
            assert mock_get.call_count == 2
            files = get_package_files(package_number, temp_data_dir)
            assert files is not None
            assert [f.name for f in files] == ["test.xml"]


class TestGetPackageFiles:
    """Tests for get_package_files function."""

    def test_returns_files_from_package(self, temp_data_dir):
        """Test that files are returned from package directory."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        xml_file = extract_dir / "test.xml"
        xml_file.write_text("<test/>")

        files = get_package_files(package_number, temp_data_dir)
        assert len(files) == 1
        assert files[0] == xml_file

    def test_returns_none_if_not_downloaded(self, temp_data_dir):
        """Test that None is returned if package not downloaded."""
        files = get_package_files(202400001, temp_data_dir)
        assert files is None

    def test_returns_none_if_directory_empty(self, temp_data_dir):
        """Test that None is returned if directory exists but is empty."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        files = get_package_files(package_number, temp_data_dir)
        assert files is None

    def test_case_insensitive_file_detection(self, temp_data_dir):
        """Test that uppercase extensions are also detected."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        xml_file = extract_dir / "test.XML"
        zip_file = extract_dir / "test.ZIP"
        xml_file.write_text("<test/>")
        zip_file.write_bytes(b"PK")

        files = get_package_files(package_number, temp_data_dir)
        assert len(files) == 2
        assert xml_file in files
        assert zip_file in files


class TestGetPackageNumber:
    """Tests for get_package_number function."""

    def test_first_issue_of_year(self):
        """Test calculation for first issue of year."""
        assert get_package_number(2024, 1) == 202400001

    def test_last_issue_of_year(self):
        """Test calculation for a high issue number."""
        assert get_package_number(2024, 253) == 202400253

    def test_different_years(self):
        """Test that different years produce different package numbers."""
        assert get_package_number(2023, 100) == 202300100
        assert get_package_number(2024, 100) == 202400100
        assert get_package_number(2023, 100) != get_package_number(2024, 100)


class TestDownloadPackageResumeBehavior:
    """Tests for download_package resume behavior."""

    def test_uses_existing_extracted_data(self, temp_data_dir):
        """Test that existing extracted data is reused without re-download."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()

        # Create existing XML files
        xml_file = extract_dir / "test.xml"
        xml_file.write_text("<test/>")

        with patch("requests.get") as mock_get:
            result = download_package(package_number, temp_data_dir)

            # Should NOT make HTTP request
            mock_get.assert_not_called()
            assert result is True

    def test_downloads_if_directory_missing(self, temp_data_dir):
        """Test that package is downloaded if directory doesn't exist."""
        package_number = 202400001

        # Create mock tar.gz archive
        tar_path = temp_data_dir / "test.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            xml_file = temp_data_dir / "temp.xml"
            xml_file.write_text("<test/>")
            tar.add(xml_file, arcname="test.xml")
            xml_file.unlink()

        tar_data = tar_path.read_bytes()
        tar_path.unlink()

        mock_response = Mock()
        mock_response.content = tar_data
        mock_response.raise_for_status = Mock()

        with patch("requests.get", return_value=mock_response):
            result = download_package(package_number, temp_data_dir)

            assert result is True
            files = get_package_files(package_number, temp_data_dir)
            assert len(files) == 1
            assert files[0].name == "test.xml"

    def test_downloads_if_directory_empty(self, temp_data_dir):
        """Test that package is downloaded if directory exists but is empty."""
        package_number = 202400001
        extract_dir = temp_data_dir / "202400001"
        extract_dir.mkdir()
        # Directory exists but has no files

        # Create mock tar.gz archive
        tar_path = temp_data_dir / "test.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            xml_file = temp_data_dir / "temp.xml"
            xml_file.write_text("<test/>")
            tar.add(xml_file, arcname="test.xml")
            xml_file.unlink()

        tar_data = tar_path.read_bytes()
        tar_path.unlink()

        mock_response = Mock()
        mock_response.content = tar_data
        mock_response.raise_for_status = Mock()

        with patch("requests.get", return_value=mock_response):
            result = download_package(package_number, temp_data_dir)

            # Should download since directory was empty
            assert result is True
            files = get_package_files(package_number, temp_data_dir)
            assert len(files) == 1


class TestDownloadYear:
    """Tests for download_year function."""

    def test_starts_from_issue_1(self, test_db, temp_data_dir):
        """Test that download always starts from issue 1."""
        # test_db is required: download_year calls init_db() and reads
        # processed_packages (get_imported_package_numbers) before fetching.
        requested_issues = []

        def mock_download(package_num, data_dir):
            issue = package_num % 100000
            requested_issues.append(issue)
            return False

        with patch(
            "awards.portals.ted.portal.download_package", side_effect=mock_download
        ):
            download_year(2024, max_issue=20, data_dir=temp_data_dir)

        assert requested_issues[0] == 1


class TestGetDownloadedPackages:
    """Tests for get_downloaded_packages function."""

    def test_no_packages(self, temp_data_dir):
        """Test when no packages exist."""
        packages = get_downloaded_packages(2024, temp_data_dir)
        assert packages == []

    def test_returns_sorted_packages(self, temp_data_dir):
        """Test that packages are returned sorted."""
        (temp_data_dir / "202400010").mkdir()
        (temp_data_dir / "202400005").mkdir()
        (temp_data_dir / "202400015").mkdir()

        packages = get_downloaded_packages(2024, temp_data_dir)
        assert packages == [202400005, 202400010, 202400015]

    def test_filters_by_year(self, temp_data_dir):
        """Test that only packages for requested year are returned."""
        (temp_data_dir / "202300010").mkdir()
        (temp_data_dir / "202400005").mkdir()
        (temp_data_dir / "202500001").mkdir()

        packages = get_downloaded_packages(2024, temp_data_dir)
        assert packages == [202400005]


class TestImportYear:
    """Tests for import_year function."""

    def test_imports_all_downloaded_packages(self, test_db, temp_data_dir):
        """Test that import_year processes all downloaded packages."""
        # Create package directories with files
        for issue in [1, 2, 3]:
            pkg_dir = temp_data_dir / f"20240000{issue}"
            pkg_dir.mkdir()
            (pkg_dir / "test.xml").write_text("<test/>")

        imported_packages = []

        def mock_import(package_num, data_dir, executor=None):
            imported_packages.append(package_num)
            return 0

        with patch("awards.portals.ted.portal.import_package", side_effect=mock_import):
            import_year(2024, temp_data_dir)

        assert imported_packages == [202400001, 202400002, 202400003]

    def test_failed_import_rolls_back_document_and_marker(self, test_db, temp_data_dir):
        package = temp_data_dir / "202500001"
        package.mkdir()
        (package / "award.xml").write_bytes(AWARD_XML.read_bytes())
        record_package = portal.record_package

        def fail_after_recording(session, package_number):
            record_package(session, package_number)
            raise RuntimeError("import interrupted")

        with patch.object(portal, "record_package", side_effect=fail_after_recording):
            with pytest.raises(RuntimeError, match="import interrupted"):
                import_year(2025, temp_data_dir)

        assert get_imported_package_numbers(2025) == set()
        with test_db.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM documents")) == 0

        import_year(2025, temp_data_dir)
        assert get_imported_package_numbers(2025) == {202500001}


def test_sync_only_downloads_and_parses_unmarked_packages(test_db, temp_data_dir):
    archive = temp_data_dir / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(AWARD_XML, arcname="award.xml")
    payload = archive.read_bytes()
    archive.unlink()

    response = Mock(content=payload)
    not_found = Mock(status_code=404)
    not_found.raise_for_status.side_effect = requests.HTTPError(response=not_found)
    args = ["--start-year", "2025", "--end-year", "2025"]
    runner = CliRunner()

    with (
        patch.object(
            portal,
            "download_year",
            partial(download_year, data_dir=temp_data_dir, max_issue=2),
        ),
        patch.object(
            portal, "import_year", partial(import_year, data_dir=temp_data_dir)
        ),
        patch.object(portal, "import_package", wraps=portal.import_package) as parse,
        patch.object(
            portal.requests, "get", side_effect=[response, not_found, response]
        ) as get,
    ):
        first = runner.invoke(cli, ["sync", *args])
        assert first.exit_code == 0, first.exception
        assert get_imported_package_numbers(2025) == {202500001}
        parse.reset_mock()
        get.reset_mock()

        second = runner.invoke(cli, ["sync", *args])
        assert second.exit_code == 0, second.exception
        assert get_imported_package_numbers(2025) == {202500001, 202500002}
        get.assert_called_once_with(
            "https://ted.europa.eu/packages/daily/202500002", timeout=30
        )
        assert [call.args[0] for call in parse.call_args_list] == [202500002]
        parse.reset_mock()
        get.reset_mock()

        third = runner.invoke(cli, ["sync", *args])
        assert third.exit_code == 0, third.exception
        parse.assert_not_called()
        get.assert_not_called()

        manual = runner.invoke(cli, ["import", "--reprocess", *args])
        assert manual.exit_code == 0, manual.exception
        assert [call.args[0] for call in parse.call_args_list] == [202500001, 202500002]

    with test_db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM documents")) == 1
        assert conn.scalar(text("SELECT count(*) FROM awards_adjusted")) > 0


def test_cli_lock_prevents_overlapping_runs_and_releases_on_error(test_db):
    runner = CliRunner()
    with pytest.raises(RuntimeError, match="run interrupted"):
        with try_scraper_lock() as acquired:
            assert acquired
            for args in (["sync"], ["import", "--start-year", "2025"]):
                blocked = runner.invoke(cli, args)
                assert blocked.exit_code == 1
                assert "Another scraper command is already running" in blocked.output
            raise RuntimeError("run interrupted")

    with try_scraper_lock() as acquired:
        assert acquired
