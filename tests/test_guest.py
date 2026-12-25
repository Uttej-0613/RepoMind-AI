from fastapi.testclient import TestClient
import io
import zipfile

import repomind.api as api
from repomind.guest import GuestMiddleware


def test_guest_isolation_and_evidence(monkeypatch):
    monkeypatch.setenv('REPOMIND_API_KEY', 'private-owner-key')
    monkeypatch.setenv('REPOMIND_LLM_API_KEY', 'must-never-call-provider')
    monkeypatch.setattr('repomind.llm.urlopen', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('Hosted inference called')))
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('sample-repo/src/private_demo_unique.py', 'def unique_guest_symbol():\n    return True\n')
    monkeypatch.setattr('repomind.workspace.download_github_archive', lambda owner, repo, destination, **kwargs: (destination.write_bytes(archive.getvalue()) and destination))
    middleware = GuestMiddleware(api.app)
    with TestClient(middleware, base_url='https://test.example') as a:
        assert a.get('/api/health').status_code == 200
        assert not middleware.guests
        r = a.get('/')
        assert r.status_code == 200
        assert 'HttpOnly' in r.headers['set-cookie']
        assert 'Secure' in r.headers['set-cookie']
        assert a.get('/api/config').json()['auth_enabled'] is False
        assert a.get('/api/config').json()['llm_enabled'] is False
        assert a.get('/api/config').json()['guest_mode'] is True
        guest_limits = a.get('/api/config').json()['import_limits']
        assert guest_limits['archive_bytes'] == 50_000_000
        assert guest_limits['indexed_bytes'] == 32_000_000
        assert guest_limits['files'] == 2_500
        response = a.post('/api/import-github', json={'url': 'https://github.com/example/sample-repo'})
        assert response.status_code == 200, response.text
        assert response.json()['root'] == 'example/sample-repo'
        assert a.get('/api/file', params={'path': 'src/private_demo_unique.py'}).status_code == 200
        assert a.get('/summary').json()['name'] == 'example/sample-repo'
        result = a.post('/ask', json={'question': 'unique_guest_symbol'})
        assert result.status_code == 200, result.text
        assert result.json()['mode'] == 'evidence'
        assert result.json()['citations']
        with TestClient(middleware, base_url='https://test.example') as b:
            assert b.get('/api/overview').json()['name'] != 'example/sample-repo'
            assert b.get('/api/file', params={'path': 'src/private_demo_unique.py'}).status_code == 404
            assert b.get('/summary').json()['name'] != 'example/sample-repo'
            assert b.get('/api/overview', headers={'Origin': 'https://elsewhere.test'}).status_code == 403
            assert b.post('/api/chat', content='x'*17000).status_code == 413
            assert b.post('/api/use-local').status_code == 200
        assert a.get('/api/overview').json()['name'] == 'example/sample-repo'
        assert a.post('/api/use-local').status_code == 200
        assert a.get('/api/file', params={'path': 'src/private_demo_unique.py'}).status_code == 404
    with TestClient(api.app) as original:
        assert original.get('/api/config').status_code == 401
        assert original.get('/api/config', headers={'X-API-Key': 'private-owner-key'}).json()['auth_enabled'] is True


def test_public_archive_endpoint_and_fallback(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from repomind.workspace import download_github_archive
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
