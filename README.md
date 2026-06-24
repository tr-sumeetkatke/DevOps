# Deploy Script

One-command deployment for all beta/dev services (web_app, react, django, drogon).

## Setup

```bash
cd "C:\Users\user\OneDrive - Toprankers online\Devops personal\deploy"
pip install -r requirements.txt
cp config.example.yaml config.yaml
# Edit config.yaml with your actual passwords and branch name
```

## Usage

### Interactive mode (menu-driven)
```bash
python deploy.py
```

### CLI mode (for scripting / quick deploys)
```bash
# Deploy everything to nova1
python deploy.py --env nova1 --services all --branch my-feature

# Deploy only web_app and drogon
python deploy.py -e nova1 -s web_app,drogon -b my-feature

# Dry-run to see what would change
python deploy.py -e nova1 -s all -b my-feature --dry-run

# Deploy react with different branch than others
python deploy.py -e nova1 -s web_app,react -b main --branch-override react=feature-ui

# List available environments
python deploy.py --list-envs
```

## How it works

```
Local Machine (Windows)
    │
    ├── SSH ──▶ Gateway (Nova Staging 1/2/3 = web_app server)
    │               │
    │               ├── web_app: git pull + rsync to /System/
    │               ├── drogon: git pull + rsync to /drogon/ + push to drogon server
    │               │
    │               ├── ssh react-beta ──▶ React/Django server
    │               │       ├── react: git pull + npm build + tmux
    │               │       └── django: git pull + runserver + tmux
    │               │
    │               └── ssh drogon-beta ──▶ Drogon server
    │                       └── restart celeryd
```

## Environments

| Name | Gateway IP | Type |
|------|-----------|------|
| nova1 | 3.110.170.14 | Nova Staging 1 |
| nova2 | 13.203.80.149 | Nova Staging 2 |
| nova3 | 3.111.43.149 | Nova Staging 3 |
| internal | 13.127.150.212 | Nova Internal |
| legacy1 | 3.6.237.109 | Legacy Staging 1 |

## Notes

- `config.yaml` contains passwords — never commit it
- Internal uses `pm2` for react (not tmux)
- Set `default_branch` in config.yaml so you don't have to type it every time
- Use `--dry-run` first if unsure about what will be deployed
