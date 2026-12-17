# Configuration Guide

Configuration reference for TruffleHog Organization Scanner.

See the [README](../README.md) for a full configuration reference. This document focuses on preset examples and tuning guidance.

## Workflow Inputs

Configurable inputs via the Actions UI (Run workflow button).

### Basic
| Input | Options | Default | Description |
|-------|---------|---------|-------------|
| `org_names` | comma-separated | (from var) | Organizations to scan |
| `open_issues` | true/false | false | Create GitHub issues |
| `issues_creation_orgs` | comma-separated | (empty) | Orgs for issue creation (empty = all) |

### Deep Scan
| Input | Options | Default | Description |
|-------|---------|---------|-------------|
| `deep_scan` | true/false | false | Scans ALL branches + full history |

**When enabled**: Sets `branch_strategy: all`, `scan_mode: full`, `skip_stale_branches: false`

### Performance
| Input | Options | Default |
|-------|---------|---------|
| `scan_parallel` | 4, 8, 12, 16 | 8 |
| `per_repo_timeout` | 3m, 5m, 10m, 15m | 5m |
| `scan_results` | verified, verified+unknown, all | verified+unknown |

### Sharding
| Input | Options | Default |
|-------|---------|---------|
| `shard_cap` | 5, 10, 15, 20 | 10 |
| `repos_per_shard` | 25, 50, 75, 100 | 50 |

### Scan Strategy
| Input | Options | Default |
|-------|---------|---------|
| `branch_strategy` | all, main-only, main-recent, protected | main-recent |
| `scan_mode` | full, recent, incremental | recent |
| `branch_lookback_days` | 7, 14, 30, 60, 90 | 30 |
| `scan_lookback_days` | 1, 3, 7, 14, 30 | 7 |

### Advanced
| Input | Options | Default |
|-------|---------|---------|
| `adaptive_timeout` | true/false | true |
| `skip_stale_branches` | true/false | true |
| `max_finding_log_lines` | 50-1000 | 300 |

## Repository Variables

Override defaults via **Settings → Secrets and variables → Actions → Variables** (no workflow file edits needed).

| Variable | Default | Description |
|----------|---------|-------------|
| `TRUFFLEHOG_VERSION` | `3.92.5` | TruffleHog version |
| `SIZE_BASED_SHARDING` | `false` | Use size-based shard assignment |
| `MAX_REPO_SIZE_KB` | `0` (unlimited) | Skip repos exceeding this size |
| `DEFAULT_OPEN_ISSUES` | `false` | Create issues on scheduled runs (must be `true` for cron-triggered scans to create issues) |

See [README.md -- Repository Variables](README.md#repository-variables) for the complete list.

## Configuration Examples

### Daily Scans (Maximum Speed)
```yaml
branch_strategy: main-only
scan_mode: recent
scan_lookback_days: 1
scan_parallel: 16
per_repo_timeout: 3m
```
**Runtime**: 2-5 min | **Use case**: Quick daily checks

### Weekly Scans (Recommended)
```yaml
branch_strategy: main-recent
scan_mode: recent
scan_lookback_days: 7
branch_lookback_days: 30
scan_parallel: 12
skip_stale_branches: true
```
**Runtime**: 3-10 min | **Use case**: Regular active branch scanning

### Monthly Deep Scans
```yaml
deep_scan: true
per_repo_timeout: 10m
scan_parallel: 8
```
**Runtime**: 15-45 min | **Use case**: Full audit

### Large Organizations (1000+ repos)
```yaml
repos_per_shard: 100
shard_cap: 20
scan_parallel: 16
branch_strategy: main-only
scan_mode: recent
scan_lookback_days: 3
```
**Runtime**: 5-12 min | **Use case**: Fast large-org scanning

### Initial Baseline Scan
```yaml
deep_scan: true
per_repo_timeout: 15m
scan_parallel: 4
max_finding_log_lines: 1000
```
**Runtime**: 30-90 min | **Use case**: First comprehensive scan

---

**See also**:
- [README.md](../README.md) - Overview and full configuration reference
- [SETUP.md](SETUP.md) - Authentication setup
- [REMEDIATION.md](REMEDIATION.md) - Secrets remediation
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) - Performance tuning
