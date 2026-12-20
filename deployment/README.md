# RepoMind public demonstration

This deployment branch retains the actual React application and read-only Python code intelligence engine. It indexes a fixed, included copy of the public RepoMind source. All visitors can browse files, dependencies, and query ranked, cited code evidence. Public GitHub archive imports, workspace switching, index mutation and live LLM calls are disabled on the server (not just hidden in the UI). The local application on main retains its original features.

```sh
docker build -f Dockerfile.demo -t repomind-demo .
docker run --rm -p 10000:10000 repomind-demo
curl -fsS http://localhost:10000/api/health
curl -fsS http://localhost:10000/api/config
curl -fsS http://localhost:10000/api/overview
```

The Render Blueprint requests a single Free instance. Confirm a $0 estimate and do not add secrets, volumes, or paid resources. First build and public endpoint checks remain necessary; there is no uptime or free-tier availability guarantee.
