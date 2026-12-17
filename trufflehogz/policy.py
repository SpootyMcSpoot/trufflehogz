from __future__ import annotations

from typing import Any, Dict, List, Optional


def _severity_rank(sev: str) -> int:
    """Get numeric rank for severity label, with safe default for unknown values."""
    try:
        return SEVERITY_ORDER.index(sev)
    except ValueError:
        return 1  # Default to sec:medium rank


# ---------------------------- Label taxonomy ----------------------------

# Applied to every issue by default, regardless of detector type.
DEFAULT_LABELS = ["security", "tool:trufflehog"]

# Ordered low-to-high so index position doubles as a numeric rank.
SEVERITY_ORDER = ["sec:low", "sec:medium", "sec:high", "sec:critical"]

# Maps TruffleHog detector names to GitHub issue severity labels.
# The highest severity across all findings in a repo determines the issue's label.
DETECTOR_SEVERITY = {
    "AWS": "sec:critical",
    "GCP": "sec:critical",
    "Azure": "sec:high",
    "GitHub": "sec:high",
    "Slack": "sec:high",
    "SlackWebhook": "sec:high",
    "Stripe": "sec:high",
    "Twilio": "sec:high",
    "SendGrid": "sec:high",
    "Mailchimp": "sec:medium",
    "Private Key": "sec:critical",
    "SSH": "sec:critical",
    "Database": "sec:high",
    "JWT": "sec:medium",
    "Kubernetes": "sec:high",
    "Docker": "sec:medium",
    "Generic": "sec:medium",
}

# Maps detector names to type labels (e.g. "secret:aws").
# These are informational -- not currently applied to issues to avoid label clutter,
# but used by normalize_detector() for consistent naming across the codebase.
DETECTOR_TYPES = {
    "AWS": "secret:aws",
    "GCP": "secret:gcp",
    "Azure": "secret:azure",
    "GitHub": "secret:github",
    "Slack": "secret:slack",
    "SlackWebhook": "secret:slack-webhook",
    "Stripe": "secret:stripe",
    "Twilio": "secret:twilio",
    "SendGrid": "secret:sendgrid",
    "Mailchimp": "secret:mailchimp",
    "Private Key": "secret:private-key",
    "SSH": "secret:ssh",
    "Database": "secret:db",
    "JWT": "secret:jwt",
    "Kubernetes": "secret:kube",
    "Docker": "secret:docker",
    "Generic": "secret:generic",
}

# Suppression labels — applied to issues to signal the scanner to skip findings
# When an issue has one of these labels, its findings hash is treated as suppressed.
SUPPRESSION_LABELS = {
    "trufflehog:false-positive": {
        "color": "cfd3d7",
        "description": "Not a real secret — scanner false positive",
    },
    "trufflehog:accepted-risk": {"color": "fbca04", "description": "Team acknowledges and accepts the risk"},
    "trufflehog:wont-fix": {
        "color": "ffffff",
        "description": "Will not be remediated (test fixture, revoked, etc.)",
    },
    "trufflehog:remediated": {"color": "0e8a16", "description": "Secret has been rotated/removed"},
}
SUPPRESSION_LABEL_NAMES = set(SUPPRESSION_LABELS.keys())

# Comment commands that map to suppression labels
COMMENT_COMMANDS = {
    "/trufflehog false-positive": "trufflehog:false-positive",
    "/trufflehog accepted-risk": "trufflehog:accepted-risk",
    "/trufflehog wont-fix": "trufflehog:wont-fix",
    "/trufflehog remediated": "trufflehog:remediated",
}

# I5: Detector-specific remediation guidance for issue bodies
DETECTOR_REMEDIATION = {
    "AWS": (
        "1. **Deactivate** the key in [IAM Console](https://console.aws.amazon.com/iam/) → Users → Security credentials\n"
        "2. **Delete** the compromised access key\n"
        "3. **Create** a new key and update all services using it\n"
        "4. Review [CloudTrail](https://console.aws.amazon.com/cloudtrail/) for unauthorized usage"
    ),
    "GCP": (
        "1. **Revoke** the service account key in [GCP Console](https://console.cloud.google.com/iam-admin/serviceaccounts)\n"
        "2. **Delete** the compromised key JSON\n"
        "3. **Create** a new key and redeploy\n"
        "4. Review [Cloud Audit Logs](https://console.cloud.google.com/logs) for unauthorized access"
    ),
    "Azure": (
        "1. **Regenerate** the key/secret in [Azure Portal](https://portal.azure.com/)\n"
        "2. **Update** all applications using the old credential\n"
        "3. Review [Azure Activity Log](https://portal.azure.com/#blade/Microsoft_Azure_ActivityLog) for unauthorized usage"
    ),
    "GitHub": (
        "1. **Revoke** the token at [GitHub Settings → Tokens](https://github.com/settings/tokens)\n"
        "2. **Create** a new fine-grained token with minimum required permissions\n"
        "3. Review [Security Log](https://github.com/settings/security-log) for unauthorized API usage"
    ),
    "Slack": (
        "1. **Revoke** the token in [Slack App Management](https://api.slack.com/apps)\n"
        "2. **Generate** a new token with required scopes\n"
        "3. Review Slack audit logs for unauthorized message access"
    ),
    "SlackWebhook": (
        "1. **Delete** the webhook in [Slack App → Incoming Webhooks](https://api.slack.com/apps)\n"
        "2. **Create** a new webhook URL and update integrations"
    ),
    "Stripe": (
        "1. **Roll** the API key in [Stripe Dashboard](https://dashboard.stripe.com/apikeys)\n"
        "2. **Update** all services using the old key\n"
        "3. Review [Stripe event logs](https://dashboard.stripe.com/events) for unauthorized activity"
    ),
    "SendGrid": (
        "1. **Revoke** the API key in [SendGrid Settings](https://app.sendgrid.com/settings/api_keys)\n"
        "2. **Create** a new key with minimum required permissions"
    ),
    "Private Key": (
        "1. **Revoke** any certificates signed with this key\n"
        "2. **Generate** a new key pair: `ssh-keygen -t ed25519` or `openssl genrsa -out new_key.pem 4096`\n"
        "3. **Re-issue** certificates or deploy the new public key\n"
        "4. **Remove** the compromised key from all authorized_keys / trust stores"
    ),
    "SSH": (
        "1. **Remove** the key from `~/.ssh/authorized_keys` on all servers\n"
        "2. **Generate** a new key: `ssh-keygen -t ed25519 -C 'replacement'`\n"
        "3. **Deploy** the new public key to required hosts\n"
        "4. Review SSH access logs (`/var/log/auth.log`) for unauthorized logins"
    ),
    "Database": (
        "1. **Rotate** the database password immediately\n"
        "2. **Update** connection strings in all services / secret managers\n"
        "3. **Review** database access logs for unauthorized queries\n"
        "4. Consider restricting access to IP allowlists"
    ),
    "Kubernetes": (
        "1. **Rotate** the service account token / kubeconfig\n"
        "2. **Delete** the compromised Secret: `kubectl delete secret <name>`\n"
        "3. Review `kubectl get events` and audit logs for unauthorized API calls"
    ),
    "Twilio": (
        "1. **Rotate** the Auth Token in [Twilio Console](https://www.twilio.com/console)\n"
        "2. **Update** all applications using the old credentials"
    ),
}


def normalize_detector(name: str) -> str:
    n = (name or "").lower()
    for k in DETECTOR_TYPES:
        if k.lower() in n:
            return k
    if "pem" in n or "private key" in n:
        return "Private Key"
    return "Generic"


def highest_severity(items: List[Dict[str, Any]]) -> str:
    """Return the highest severity label across all items."""
    highest = "sec:low"
    for it in items:
        det = normalize_detector(str(it.get("detector", "")))
        sev = DETECTOR_SEVERITY.get(det, "sec:medium")
        if _severity_rank(sev) > _severity_rank(highest):
            highest = sev
    return highest


def labels_for_items(items: List[Dict[str, Any]], extra: Optional[List[str]] = None) -> List[str]:
    """Build a concise label set: base labels + highest severity only + needs-triage.

    Previous approach added every unique severity AND every detector-type label,
    producing 10-15 labels per issue.  Now we keep only the highest severity
    (the most actionable signal) and leave detector detail in the issue body.
    """
    labels = set(DEFAULT_LABELS)
    sev = highest_severity(items)
    labels.add(sev)
    labels.add("needs-triage")
    if extra:
        labels.update([s.strip() for s in extra if s.strip()])
    return sorted(labels)
