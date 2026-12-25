import io
import stat
import zipfile
import pytest

from repomind.workspace import (
    ImportErrorSafe, MAX_ARCHIVE_BYTES, MAX_GUEST_ARCHIVE_BYTES,
    download_github_archive, extract_source_archive, parse_github_url, Workspace,
)


def archive_of(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w') as z:
        for name, data in files.items():
            z.writestr(name, data)
    return output.getvalue()


def fake_download(data):
    def download(owner, repo, destination, **kwargs):
        destination.write_bytes(data)
        return destination
    return download


def test_valid_import(tmp_path, monkeypatch):
    data = archive_of({'root/src/health.py': 'def health():\n    return "ok"\n', 'root/node_modules/vendor.js': 'const vendor = () => 1'})
    monkeypatch.setattr('repomind.workspace.download_github_archive', fake_download(data))
    workspace = Workspace(tmp_path / 'data')
    result = workspace.import_github('https://github.com/owner/repo')
    assert result['files_scanned'] == 1
    assert workspace.index().search('health')[0]['path'] == 'src/health.py'
    assert Workspace(tmp_path / 'data').info()['name'] == 'owner/repo'


def test_path_traversal_rejected(tmp_path):
    data = archive_of({'root/../../outside.py': 'def no(): pass'})
    with pytest.raises(ImportErrorSafe, match='Unsafe archive path'):
        extract_source_archive(data, tmp_path / 'out')


def test_backslash_archive_path_rejected(tmp_path):
    data = archive_of({'root\\..\\outside.py': 'def no(): pass'})
    with pytest.raises(ImportErrorSafe, match='Unsafe archive path'):
        extract_source_archive(data, tmp_path / 'out')


def test_bad_remote_urls_rejected():
    for url in ['https://github.com.evil.com/u/r', 'https://github.com/u/r/tree/main', 'https://127.0.0.1/x/y', 'file:///etc/passwd']:
        with pytest.raises(ImportErrorSafe):
            parse_github_url(url)


def test_zip_symlink_skipped(tmp_path):
    blob = io.BytesIO()
    link = zipfile.ZipInfo('root/shortcut.py')
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(blob, 'w') as z:
        z.writestr(link, '../../etc/passwd')
        z.writestr('root/valid.py', 'def yes(): return True')
    assert extract_source_archive(blob.getvalue(), tmp_path / 'sources') == 1
    assert not (tmp_path / 'sources/shortcut.py').exists()


def test_unsupported_files_rejected(tmp_path):
    with pytest.raises(ImportErrorSafe, match='No supported'):
        extract_source_archive(archive_of({'root/package.json': '{}'}), tmp_path / 'source')


def test_extraction_respects_source_byte_budget(tmp_path):
    data = archive_of({'root/a.py': '1234', 'root/b.py': '5678'})
    with pytest.raises(ImportErrorSafe, match='No supported'):
        extract_source_archive(data, tmp_path / 'source', max_total_bytes=3)


def test_archive_download_streams_more_than_old_12mb_limit(tmp_path, monkeypatch):
    payload = b'x' * 13_000_000

    class Response(io.BytesIO):
        headers = {}

    monkeypatch.setattr('repomind.workspace.urlopen', lambda req, timeout: Response(payload))
    destination = tmp_path / 'repo.zip'
    result = download_github_archive('example', 'project', destination)
    assert result == destination
    assert destination.stat().st_size == len(payload)
    assert MAX_ARCHIVE_BYTES == 50_000_000
    assert MAX_GUEST_ARCHIVE_BYTES == 25_000_000


def test_archive_download_rejects_content_length_over_limit(tmp_path, monkeypatch):
    class Response(io.BytesIO):
        headers = {'Content-Length': '10000001'}

    monkeypatch.setattr('repomind.workspace.urlopen', lambda req, timeout: Response(b'x'))
    destination = tmp_path / 'repo.zip'
    with pytest.raises(ImportErrorSafe, match='10 MB compressed limit'):
        download_github_archive('example', 'project', destination, max_bytes=10_000_000)
    assert not destination.exists()


def test_archive_entry_count_is_bounded(tmp_path, monkeypatch):
    import repomind.workspace as workspace_module
    data = archive_of({'root/a.py': 'def a(): pass', 'root/b.py': 'def b(): pass'})
    monkeypatch.setattr(workspace_module, 'MAX_ARCHIVE_ENTRIES', 1)
    with pytest.raises(ImportErrorSafe, match='too many entries'):
        extract_source_archive(data, tmp_path / 'source')


def test_public_archive_endpoint_and_fallback(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    seen = []

    class Response(io.BytesIO):
        headers = {}

    def fake_open(req, timeout):
        seen.append(req.full_url)
        if len(seen) == 1:
            raise HTTPError(req.full_url, 503, 'temporary', {}, None)
        return Response(b'archive')

    monkeypatch.setattr('repomind.workspace.urlopen', fake_open)
    destination = tmp_path / 'archive.zip'
    assert download_github_archive('example', 'project', destination) == destination
    assert destination.read_bytes() == b'archive'
    assert seen == [
        'https://codeload.github.com/example/project/zip/HEAD',
        'https://api.github.com/repos/example/project/zipball',
    ]
