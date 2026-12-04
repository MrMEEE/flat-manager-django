from django.db import models
from django.conf import settings
from django.core.exceptions import ValidationError
import secrets
import os


def generate_repository_token():
    """Generate a random value for Token.token (64 hex characters)."""
    return secrets.token_hex(32)


class GPGKey(models.Model):
    """
    GPG key for signing repositories.
    """
    name = models.CharField(max_length=255, help_text="Key name/description")
    email = models.EmailField(help_text="Email associated with the key")
    key_id = models.CharField(max_length=16, unique=True, help_text="GPG key ID")
    fingerprint = models.CharField(max_length=40, unique=True, help_text="GPG key fingerprint")
    public_key = models.TextField(help_text="Public key (ASCII armored)")
    private_key = models.TextField(help_text="Private key (ASCII armored, encrypted)")
    passphrase_hint = models.CharField(max_length=255, blank=True, help_text="Hint for the passphrase")
    expires_at = models.DateField(null=True, blank=True, help_text="Key expiry date (null = never expires)")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='gpg_keys')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    organisations = models.ManyToManyField('Organisation', blank=True, related_name='gpg_keys')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'GPG Key'
        verbose_name_plural = 'GPG Keys'
    
    def __str__(self):
        return f"{self.name} ({self.key_id})"


class Repository(models.Model):
    """
    Flatpak repository model.
    """
    name = models.CharField(max_length=255, unique=True)
    collection_id = models.CharField(max_length=255, default='', blank=True, help_text="Collection ID for the repository (e.g., org.example.Repo)")
    description = models.TextField(blank=True)
    gpg_key = models.ForeignKey(GPGKey, on_delete=models.SET_NULL, null=True, blank=True, related_name='repositories', help_text="GPG key for signing")
    parent_repos = models.ManyToManyField('self', symmetrical=False, blank=True, related_name='child_repos', help_text="Parent repositories in the lifecycle")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='repositories')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    organisations = models.ManyToManyField('Organisation', blank=True, related_name='repositories')

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Repositories'
    
    def __str__(self):
        return self.name
    
    @property
    def folder_name(self):
        """Filesystem-safe version of the repository name (spaces → hyphens)."""
        return self.name.replace(' ', '-')

    @property
    def repo_path(self):
        """Get the filesystem path for this repository."""
        return os.path.join(settings.REPOS_BASE_PATH, self.folder_name)

    def get_public_key_path(self):
        """Get the path where the public GPG key should be stored."""
        if self.gpg_key:
            return os.path.join(settings.REPOS_BASE_PATH, f"{self.folder_name}.gpg")
        return None
class RepositorySubset(models.Model):
    """
    Repository subset configuration for partial repository mirrors.
    """
    repository = models.ForeignKey(Repository, on_delete=models.CASCADE, related_name='subsets')
    name = models.CharField(max_length=255, help_text="Subset name")
    collection_id = models.CharField(max_length=255, help_text="Collection ID for this subset")
    base_url = models.URLField(blank=True, help_text="Base URL for this subset")
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['name']
        unique_together = [['repository', 'name']]
    
    def __str__(self):
        return f"{self.repository.name} - {self.name}"


GLOBAL_ORGANISATION_NAME = 'Global'


class Organisation(models.Model):
    """
    An organisation that owns or is responsible for one or more packages,
    BuildStream sources, or external refs.
    """
    name = models.CharField(max_length=255, unique=True, help_text="Organisation name")
    responsible_name = models.CharField(max_length=255, help_text="Name of the responsible person")
    responsible_email = models.EmailField(help_text="Email of the responsible person")
    description = models.TextField(blank=True, help_text="Optional description")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Organisation'
        verbose_name_plural = 'Organisations'

    def save(self, *args, **kwargs):
        if self.pk is None and self.name == GLOBAL_ORGANISATION_NAME:
            raise ValidationError('The Global organisation is managed by the system.')
        if self.pk is not None:
            original = type(self).objects.filter(pk=self.pk).first()
            if original and original.name == GLOBAL_ORGANISATION_NAME:
                changed = any(getattr(original, field) != getattr(self, field) for field in (
                    'name', 'responsible_name', 'responsible_email', 'description',
                ))
                if changed:
                    raise ValidationError('The Global organisation cannot be edited.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.name == GLOBAL_ORGANISATION_NAME:
            raise ValidationError('The Global organisation cannot be deleted.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return self.name


class Package(models.Model):
    """
    Flatpak package configuration (formerly Build).
    Represents the package definition and current build state.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('building', 'Building'),
        ('built', 'Built'),
        ('committing', 'Committing'),
        ('committed', 'Committed'),
        ('publishing', 'Publishing'),
        ('published', 'Published'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]

    repository = models.ForeignKey(Repository, on_delete=models.CASCADE, related_name='packages')
    package_id = models.CharField(max_length=255, help_text="Flatpak application ID (e.g., org.example.MyApp)")
    package_name = models.CharField(max_length=255, help_text="Human-readable package name (e.g., My Application)")

    # Build source - either git repo OR upload pre-built packages
    git_repo_url = models.URLField(blank=True, help_text="Git repository URL to build from")
    git_branch = models.CharField(max_length=100, blank=True, default='master', help_text="Git branch to build")
    manifest_file = models.CharField(
        max_length=500, blank=True, default='',
        help_text="Relative path to manifest file inside the repo (e.g. subdir/org.example.App.json). Leave blank for auto-detection."
    )
    
    # Build configuration
    version = models.CharField(max_length=255, blank=True, help_text="Version number (extracted from manifest if git-based)")
    branch = models.CharField(max_length=100, default='stable', help_text="Flatpak branch (stable/beta/etc)")
    arch = models.CharField(max_length=50, default='x86_64')
    installation_type = models.CharField(
        max_length=10,
        choices=[('system', 'System'), ('user', 'User')],
        default='user',
        help_text="Install dependencies as system or user"
    )
    
    # Upstream version tracking
    upstream_url = models.URLField(
        blank=True,
        help_text="Upstream git repository URL to watch for new tags (e.g. https://github.com/user/repo)"
    )
    upstream_version = models.CharField(
        max_length=100, blank=True,
        help_text="Latest upstream version tag (auto-fetched)"
    )
    upstream_checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the upstream version was last checked"
    )
    upstream_release_date = models.DateField(
        null=True, blank=True,
        help_text="Release date of the current upstream version (from git tag date or version script)"
    )
    upstream_version_first_seen_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the current upstream_version was first detected by this system"
    )
    upstream_version_script = models.TextField(
        blank=True,
        help_text=(
            "Optional script to determine the latest upstream version. "
            "Include a shebang line (#!/bin/bash or #!/usr/bin/env python3). "
            "Print the version on the first line of stdout. "
            "Optionally print the release date on the second line (any format, e.g. 2025-03-14). "
            "If the date is omitted, the date when this version was first detected is used. "
            "Falls back to git tag detection if empty or if the script fails."
        )
    )

    # Version scheme (auto-extracted from manifest x-checker-data)
    VERSION_SCHEME_CHOICES = [
        ('', 'None / default'),
        ('odd-minor-is-unstable', 'Odd minor is unstable'),
    ]
    version_scheme = models.CharField(
        max_length=50, blank=True, default='',
        choices=VERSION_SCHEME_CHOICES,
        help_text="Version scheme extracted from the Flatpak manifest's x-checker-data (auto-populated)"
    )
    upstream_unstable_version = models.CharField(
        max_length=100, blank=True,
        help_text="Latest unstable upstream version per version_scheme (only set when newer than the stable upstream version; auto-populated)"
    )

    # Available version tracking (manifest/repo scan, without a full build)
    available_version = models.CharField(
        max_length=100, blank=True,
        help_text="Version detected from manifest/repo without a full build (auto-refreshed)"
    )
    available_version_checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the available version was last scanned"
    )

    # Build results
    source_commit = models.CharField(max_length=255, blank=True, help_text="Git commit hash that was built")
    commit_hash = models.CharField(max_length=255, blank=True, help_text="OSTree commit hash")
    produced_refs = models.TextField(blank=True, default='', help_text="Newline-separated OSTree refs produced by the last successful build.")
    dependencies = models.JSONField(null=True, blank=True, help_text="Detected Flatpak dependencies")
    deps_need_rebuild = models.BooleanField(
        default=False,
        help_text="True when one or more dependency ExternalRefs have a newer upstream commit than what this package was last built against"
    )
    error_message = models.TextField(blank=True, help_text="Error message if build failed")
    
    # Current build state
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    build_number = models.IntegerField(default=1, help_text="Next build attempt number (increments on retry)")
    
    # Metadata
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='packages')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    organisations = models.ManyToManyField(
        'Organisation', blank=True, related_name='packages',
        help_text="Organisations responsible for this package",
    )

    class Meta:
        ordering = ['-created_at']
        unique_together = [['repository', 'package_id', 'arch', 'branch', 'git_branch']]
    
    def __str__(self):
        return f"{self.package_name} ({self.package_id})"

    @property
    def available_version_is_newer(self):
        """Return True when available_version is strictly newer than the last built version."""
        if not self.available_version or not self.version:
            return False
        try:
            from packaging.version import Version
            return Version(self.available_version) > Version(self.version)
        except Exception:
            # Fall back to plain string inequality if either string is not PEP-440
            return self.available_version != self.version

    def clean(self):
        """Validate that repositories with parent repos cannot have packages."""
        from django.core.exceptions import ValidationError
        if self.repository and self.repository.parent_repos.exists():
            raise ValidationError(
                "Cannot create packages for repositories that have parent repositories. "
                "Packages should be created in parent repositories and flow down."
            )


class AppMetadata(models.Model):
    """Cached public metadata used by the Flathub-compatible API."""

    package = models.OneToOneField(Package, on_delete=models.CASCADE, related_name='app_metadata')
    summary = models.CharField(max_length=500, blank=True)
    description = models.TextField(blank=True)
    homepage = models.URLField(blank=True)
    icon_url = models.URLField(blank=True)
    screenshots = models.JSONField(default=list, blank=True)
    developer_name = models.CharField(max_length=255, blank=True)
    categories = models.JSONField(default=list, blank=True)
    keywords = models.JSONField(default=list, blank=True)
    is_verified = models.BooleanField(default=False)
    is_mobile = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Metadata for {self.package.package_id}"


class AppPickTheme(models.Model):
    """Editorial theme used to group curated app selections."""

    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']


class AppPickSelection(models.Model):
    """A dated editorial app selection exposed by the Flathub API."""

    KIND_CHOICES = [
        ('day', 'App of the Day'),
        ('week', 'App of the Week'),
        ('curated', 'Curated Selection'),
    ]

    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='app_picks')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    date = models.DateField()
    title = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    theme = models.ForeignKey(
        AppPickTheme, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='selections',
    )
    rank = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name='created_app_picks',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['date', 'rank', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['package', 'kind', 'date'],
                name='unique_app_pick_package_kind_date',
            ),
        ]


class ModerationRequest(models.Model):
    """Auditable moderation request for a package."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='moderation_requests')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name='submitted_moderation_requests',
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_moderation_requests',
    )
    reason = models.TextField(blank=True)
    review_comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class QualityModerationResult(models.Model):
    """Latest persisted quality moderation result for an application."""

    package = models.OneToOneField(Package, on_delete=models.CASCADE, related_name='quality_moderation')
    status = models.CharField(max_length=20, default='pending')
    fullscreen = models.BooleanField(default=False)
    guidelines = models.JSONField(default=list, blank=True)
    review_comment = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='quality_reviews',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class BuildStreamSource(models.Model):
    """
    A BuildStream project that produces one or more Flatpak refs (runtimes, SDKs, …).
    Unlike Package, there is no single application ID — the BST element can export
    many refs at once (e.g. freedesktop-sdk's flatpak-release-repo.bst).
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('building', 'Building'),
        ('built', 'Built'),
        ('committing', 'Committing'),
        ('committed', 'Committed'),
        ('publishing', 'Publishing'),
        ('published', 'Published'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]

    repository = models.ForeignKey(
        Repository, on_delete=models.CASCADE, related_name='bst_sources',
    )
    name = models.CharField(
        max_length=255,
        help_text="Display name for this BuildStream source (e.g. freedesktop-sdk)",
    )
    git_repo_url = models.URLField(
        help_text="Git repository containing the BuildStream project (must have a project.conf)",
    )
    git_branch = models.CharField(
        max_length=100, default='master',
        help_text="Git branch or tag to build from",
    )
    bst_element = models.CharField(
        max_length=255,
        help_text="BuildStream element to build (e.g. flatpak-release-repo.bst). "
                  "The element must produce an OSTree flatpak repo in its artifact.",
    )

    BST_VERSION_CHOICES = [
        ('bst2', 'BuildStream 2'),
        ('bst1', 'BuildStream 1 (legacy)'),
    ]
    bst_version = models.CharField(
        max_length=10, choices=BST_VERSION_CHOICES, default='bst2',
        help_text="BuildStream major version. BST 1 and BST 2 have incompatible project.conf formats.",
    )

    # Build state
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    build_number = models.IntegerField(default=1)
    version = models.CharField(max_length=255, blank=True)
    source_commit = models.CharField(max_length=255, blank=True)
    error_message = models.TextField(blank=True)
    # Newline-separated list of OSTree refs produced by the last successful build
    # (captured from `ostree refs --repo=<checkout>` after `bst artifact checkout`).
    produced_refs = models.TextField(blank=True, default='')

    # Metadata
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name='bst_sources',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    organisations = models.ManyToManyField(
        'Organisation', blank=True, related_name='bst_sources',
        help_text="Organisations responsible for this BuildStream source",
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'BuildStream Source'
        verbose_name_plural = 'BuildStream Sources'

    def __str__(self):
        return f"{self.name} ({self.bst_element})"


class Build(models.Model):
    """
    Build history record - stores each build attempt.
    """
    STATUS_CHOICES = [
        ('building', 'Building'),
        ('built', 'Built'),
        ('committing', 'Committing'),
        ('committed', 'Committed'),
        ('publishing', 'Publishing'),
        ('published', 'Published'),
        ('failed', 'Failed'),
        ('cancelled', 'Cancelled'),
    ]
    
    package = models.ForeignKey(
        Package, on_delete=models.CASCADE, related_name='builds',
        null=True, blank=True,
    )
    bst_source = models.ForeignKey(
        'BuildStreamSource', on_delete=models.CASCADE, related_name='builds',
        null=True, blank=True,
    )
    build_number = models.IntegerField(help_text="Build attempt number (1, 2, 3...)")
    
    # Build results
    version = models.CharField(max_length=100, blank=True, help_text="Detected application version")
    source_commit = models.CharField(max_length=64, blank=True, help_text="Git commit hash that was built")
    commit_hash = models.CharField(max_length=64, blank=True, help_text="OSTree commit hash")
    dependencies = models.JSONField(default=dict, blank=True, help_text="Flatpak SDK/runtime dependencies")
    
    # Build state
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='building')
    error_message = models.TextField(blank=True)
    celery_task_id = models.CharField(max_length=255, blank=True, help_text="Celery task ID — used to revoke/terminate the task on cancel")
    
    # Timestamps
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        ordering = ['-build_number']
        unique_together = [['package', 'build_number']]
        indexes = [
            models.Index(fields=['package', '-build_number']),
            models.Index(fields=['status']),
            models.Index(fields=['-started_at']),
        ]
    
    def __str__(self):
        if self.package_id:
            return f"{self.package.package_name} - Build #{self.build_number}"
        if self.bst_source_id:
            return f"{self.bst_source.name} (BST) - Build #{self.build_number}"
        return f"Build #{self.build_number}"


class BuildExternalRef(models.Model):
    """
    Records which ExternalRef (and which upstream commit of it) a Build was
    compiled against.  Created when a build completes successfully and the
    package.dependencies field is populated.

    The upstream_commit_at_build field stores the value of
    ExternalRef.upstream_commit at the moment the build finished — this is
    the baseline used later to decide whether a rebuild is needed.
    """
    build = models.ForeignKey(
        Build, on_delete=models.CASCADE, related_name='external_ref_snapshots',
    )
    external_ref = models.ForeignKey(
        'ExternalRef', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='build_snapshots',
        help_text="The ExternalRef used as a dependency in this build"
    )
    # Denormalised copy so we retain the info even if the ExternalRef is deleted
    ref = models.CharField(
        max_length=500,
        help_text="Full OSTree ref string (e.g. runtime/org.kde.Platform/x86_64/6.8)"
    )
    upstream_commit_at_build = models.CharField(
        max_length=64, blank=True,
        help_text="upstream_commit value at the time this build completed"
    )

    class Meta:
        ordering = ['ref']
        unique_together = [['build', 'ref']]

    def __str__(self):
        return f"{self.ref} @ {self.upstream_commit_at_build[:12] or '?'} (Build #{self.build.build_number})"


class BuildArtifact(models.Model):
    """
    Build artifacts (uploaded files).
    """
    build = models.ForeignKey(Build, on_delete=models.CASCADE, related_name='artifacts')
    filename = models.CharField(max_length=255)
    file_path = models.CharField(max_length=512)
    file_size = models.BigIntegerField()
    checksum = models.CharField(max_length=64)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"Build #{self.build.build_number} - {self.filename}"


class BuildLog(models.Model):
    """
    Build logs for tracking build progress.
    """
    build = models.ForeignKey(Build, on_delete=models.CASCADE, related_name='logs')
    message = models.TextField()
    level = models.CharField(max_length=20, default='info')
    timestamp = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['timestamp']
        indexes = [
            models.Index(fields=['build', 'timestamp']),
        ]
    
    def __str__(self):
        return f"Build #{self.build.build_number} - {self.level}"


class Token(models.Model):
    """
    Repository tokens for access control.

    NOT ENFORCED: nothing validates an incoming request against these tokens and
    token_type has no conditional logic, so a token currently grants no access.
    """
    TOKEN_TYPES = [
        ('upload', 'Upload'),
        ('download', 'Download'),
        ('admin', 'Admin'),
    ]
    
    repository = models.ForeignKey(Repository, on_delete=models.CASCADE, related_name='tokens')
    name = models.CharField(max_length=255)
    token = models.CharField(max_length=64, unique=True, default=generate_repository_token)
    token_type = models.CharField(max_length=20, choices=TOKEN_TYPES)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    
    class Meta:
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.repository.name} - {self.name}"


class SiteConfig(models.Model):
    """
    Singleton model for site-wide configuration settings.
    Access via SiteConfig.get_solo().
    """
    failed_builds_to_keep = models.PositiveIntegerField(
        default=1,
        help_text="Number of failed builds to keep per package (oldest are deleted automatically)"
    )
    upstream_version_check_interval_hours = models.PositiveIntegerField(
        default=1,
        help_text="How often (in hours) to automatically check for new upstream versions. Set to 0 to disable."
    )
    available_version_check_interval_hours = models.PositiveIntegerField(
        default=6,
        help_text="How often (in hours) to scan git repos for an available version. Set to 0 to disable."
    )
    build_timeout_minutes = models.PositiveIntegerField(
        default=120,
        help_text="Maximum time (in minutes) allowed for a single flatpak-builder run. Increase for large packages."
    )
    stale_build_check_interval_seconds = models.PositiveIntegerField(
        default=30,
        help_text="How often (in seconds) to check for stuck builds. Set to 0 to disable. Default: 30."
    )
    stale_build_timeout_minutes = models.PositiveIntegerField(
        default=30,
        help_text="Minutes of log inactivity before an in-progress build is considered stuck and marked as failed."
    )
    bst_checkout_timeout_minutes = models.PositiveIntegerField(
        default=30,
        help_text="Maximum time (in minutes) allowed for 'bst artifact checkout' and the subsequent 'flatpak build-commit-from' import. Increase for large SDKs."
    )
    promotion_retry_interval_minutes = models.PositiveIntegerField(
        default=1,
        help_text="How often (in minutes) to check for and retry pending promotions. Set to 0 to disable."
    )
    promotion_stale_timeout_minutes = models.PositiveIntegerField(
        default=10,
        help_text=(
            "Minutes after which a pending or in-progress promotion is considered stuck and marked as failed. "
            "Set to 0 to never expire."
        )
    )
    client_stale_hours = models.PositiveIntegerField(
        default=24,
        help_text="Hours without a client check-in before the client is shown as stale/red."
    )
    external_ref_check_interval_hours = models.PositiveIntegerField(
        default=6,
        help_text="How often (in hours) to check external refs for upstream commit changes. Set to 0 to disable."
    )
    dependency_ref_check_interval_hours = models.PositiveIntegerField(
        default=6,
        help_text="How often (in hours) to re-evaluate which packages need a rebuild due to updated dependency refs. Set to 0 to disable."
    )
    bst1_venv_path = models.CharField(
        max_length=500,
        blank=True,
        default='/opt/flat-manager/bst1-venv',
        help_text=(
            "Path to the virtualenv root that has BuildStream 1 installed "
            "(e.g. /opt/flat-manager/bst1-venv). "
            "Must be created with Python 3.11 or earlier — BST 1 is incompatible with Python 3.12+. "
            "Leave empty to fall back to the value in settings.py."
        ),
    )
    timezone = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text=(
            "IANA timezone name used for displaying dates and times in the web UI "
            "(e.g. Europe/Copenhagen, America/New_York). "
            "Leave empty to use the system default (UTC)."
        ),
    )
    class Meta:
        verbose_name = 'Site Configuration'

    def __str__(self):
        return 'Site Configuration'

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Promotion(models.Model):
    """
    Tracks promotion of a published build to a child repository.
    Each record represents one build being pushed to one target repo.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('promoting', 'Promoting'),
        ('promoted', 'Promoted'),
        ('failed', 'Failed'),
    ]

    build = models.ForeignKey(Build, on_delete=models.CASCADE, related_name='promotions')
    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='promotions')
    target_repo = models.ForeignKey(Repository, on_delete=models.CASCADE, related_name='promotions')
    workflow = models.ForeignKey('PromotionWorkflow', on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error_message = models.TextField(blank=True)
    promoted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='promotions'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Promotion'
        constraints = [
            models.UniqueConstraint(fields=['build', 'target_repo'], name='unique_build_target_repo'),
        ]

    def __str__(self):
        return f"{self.package.package_name} → {self.target_repo.name} (Build #{self.build.build_number})"


class BstPromotion(models.Model):
    """
    Tracks promotion of a published BST build to a child repository.
    Mirrors Promotion but for BuildStreamSource instead of Package.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('promoting', 'Promoting'),
        ('promoted', 'Promoted'),
        ('failed', 'Failed'),
    ]

    build = models.ForeignKey(Build, on_delete=models.CASCADE, related_name='bst_promotions')
    workflow = models.ForeignKey('PromotionWorkflow', on_delete=models.SET_NULL, null=True, blank=True)
    bst_source = models.ForeignKey(
        BuildStreamSource, on_delete=models.CASCADE, related_name='promotions'
    )
    target_repo = models.ForeignKey(
        Repository, on_delete=models.CASCADE, related_name='bst_promotions'
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error_message = models.TextField(blank=True)
    promoted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='bst_promotions',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'BST Promotion'
        constraints = [
            models.UniqueConstraint(
                fields=['build', 'target_repo'], name='unique_bst_build_target_repo'
            ),
        ]

    def __str__(self):
        return f"{self.bst_source.name} → {self.target_repo.name} (Build #{self.build.build_number})"


class FlatpakRemote(models.Model):
    """
    A Flatpak remote used by the builder to install SDK and runtime dependencies.
    Multiple remotes can be configured; they are tried in priority order.
    """
    name = models.CharField(
        max_length=100,
        unique=True,
        help_text="Remote name as known to flatpak (e.g. 'flathub')"
    )
    url = models.URLField(
        max_length=500,
        help_text="URL of the .flatpakrepo file used to register the remote if not already present"
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Only active remotes are used during builds"
    )
    priority = models.PositiveIntegerField(
        default=0,
        help_text="Remotes with a lower number are tried first (0 = highest priority)"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['priority', 'name']
        verbose_name = 'Flatpak Remote'
        verbose_name_plural = 'Flatpak Remotes'

    def __str__(self):
        status = '' if self.is_active else ' (inactive)'
        return f"{self.name}{status}"


class ExternalRef(models.Model):
    """
    An OSTree ref pulled from a configured flatpak remote and hosted in one of
    our repositories.  Think of it as a "mirrored dependency" — the ref is
    fetched via  ostree pull  from the upstream remote and then published into
    a parent repository exactly like a built Package.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('pulling', 'Pulling'),
        ('pulled', 'Pulled'),
        ('publishing', 'Publishing'),
        ('published', 'Published'),
        ('failed', 'Failed'),
    ]

    repository = models.ForeignKey(
        'Repository', on_delete=models.CASCADE, related_name='external_refs',
        help_text="Target parent repository to publish the ref into"
    )
    remote = models.ForeignKey(
        'FlatpakRemote', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='external_refs',
        help_text="The flatpak remote this ref originates from"
    )
    # The full OSTree ref string, e.g. runtime/org.kde.Platform/x86_64/5.15
    ref = models.CharField(max_length=500, help_text="Full OSTree ref (e.g. runtime/org.kde.Platform/x86_64/5.15)")
    # Friendly display name derived from the ref (e.g. org.kde.Platform)
    display_name = models.CharField(max_length=255, blank=True)

    commit_hash = models.CharField(max_length=64, blank=True)
    # Upstream tracking: the latest commit seen on the remote, checked periodically
    upstream_commit = models.CharField(
        max_length=64, blank=True,
        help_text="Latest commit hash seen on the upstream remote (populated by periodic check)"
    )
    upstream_checked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When we last queried the upstream remote for a new commit"
    )
    update_available = models.BooleanField(
        default=False,
        help_text="True when upstream_commit differs from the last pulled commit_hash"
    )
    dependencies = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Resolved dependency snapshot from upstream metadata "
            "(direct + transitive refs)"
        ),
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error_message = models.TextField(blank=True)
    log = models.TextField(blank=True, help_text="Pull/publish log output")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        related_name='external_refs'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_pulled_at = models.DateTimeField(null=True, blank=True)
    organisations = models.ManyToManyField(
        'Organisation', blank=True, related_name='external_refs',
        help_text="Organisations responsible for this external ref",
    )

    class Meta:
        ordering = ['-created_at']
        unique_together = [['repository', 'ref']]

    def __str__(self):
        return f"{self.display_name or self.ref} → {self.repository.name}"

    def save(self, *args, **kwargs):
        if not self.display_name:
            # Derive friendly name from ref: runtime/org.kde.Platform/x86_64/5.15 → org.kde.Platform/5.15
            parts = self.ref.split('/')
            if len(parts) >= 4:
                self.display_name = f"{parts[1]}/{parts[3]}"
            else:
                self.display_name = self.ref
        super().save(*args, **kwargs)


class ExternalRefVersion(models.Model):
    """
    Immutable snapshot of an ExternalRef pull identified by commit hash.
    Each commit for a given ExternalRef appears only once.
    """
    STATUS_CHOICES = [
        ('pulled', 'Pulled'),
        ('published', 'Published to Source Repo'),
        ('failed', 'Failed'),
    ]

    external_ref = models.ForeignKey(
        ExternalRef, on_delete=models.CASCADE, related_name='versions'
    )
    ref = models.CharField(
        max_length=500,
        help_text="Ref string snapshot used for this version (e.g. runtime/org.kde.Platform/x86_64/49)",
    )
    commit_hash = models.CharField(
        max_length=64,
        help_text="Immutable commit hash identifying this external ref version",
    )
    upstream_commit = models.CharField(
        max_length=64,
        blank=True,
        help_text="Upstream commit observed when this version was pulled",
    )
    pulled_at = models.DateTimeField(auto_now_add=True)
    source_published_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this version was published to external_ref.repository",
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pulled')
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ['-pulled_at']
        constraints = [
            models.UniqueConstraint(
                fields=['external_ref', 'commit_hash'],
                name='unique_external_ref_commit_hash',
            ),
        ]

    def __str__(self):
        return (
            f"{self.external_ref.display_name or self.external_ref.ref}"
            f"@{self.commit_hash[:12]}"
        )


class PromotionWorkflow(models.Model):
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(max_length=20, default='pending')
    plan = models.JSONField(default=dict)
    steps = models.JSONField(default=list)
    error_message = models.TextField(blank=True)


class ExternalRefPromotion(models.Model):
    """
    Tracks promotion of a published ExternalRef to a child repository.
    Mirrors Promotion but uses ExternalRef instead of Build/Package.
    """
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('promoting', 'Promoting'),
        ('promoted', 'Promoted'),
        ('failed', 'Failed'),
    ]

    external_ref = models.ForeignKey(
        ExternalRef, on_delete=models.CASCADE, related_name='promotions'
    )
    workflow = models.ForeignKey('PromotionWorkflow', on_delete=models.SET_NULL, null=True, blank=True)
    external_ref_version = models.ForeignKey(
        'ExternalRefVersion',
        on_delete=models.CASCADE,
        related_name='promotions',
        null=True,
        blank=True,
    )
    target_repo = models.ForeignKey(
        'Repository', on_delete=models.CASCADE, related_name='external_ref_promotions'
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error_message = models.TextField(blank=True)
    promoted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='external_ref_promotions',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'External Ref Promotion'
        constraints = [
            models.UniqueConstraint(
                fields=['external_ref_version', 'target_repo'],
                name='unique_external_ref_version_target_repo',
            ),
        ]

    def __str__(self):
        return f"{self.external_ref.display_name or self.external_ref.ref} → {self.target_repo.name}"


class Client(models.Model):
    """
    Represents a machine that consumes flatpak repositories managed by this server.
    Records are created/updated via the /api/client-checkin/ endpoint.
    """
    hostname = models.CharField(
        max_length=255,
        unique=True,
        help_text="Hostname of the client machine."
    )
    serial_number = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text="Hardware serial number reported by the client machine."
    )
    machine_type = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text="Hardware model/type reported by the client machine."
    )
    bios_version = models.CharField(
        max_length=100,
        blank=True,
        default='',
        help_text="BIOS/firmware version reported by the client machine (e.g. '01.04.03')."
    )
    last_checkin = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp of the most recent check-in from this client."
    )
    remotes = models.JSONField(
        default=list,
        help_text="All flatpak remotes on the client: [{name, url}, ...]."
    )
    managed_remotes = models.JSONField(
        default=list,
        help_text="Names of remotes that point to this server."
    )
    installed_count = models.IntegerField(default=0)
    foreign_count = models.IntegerField(
        default=0,
        help_text="Flatpaks installed from remotes NOT managed by this server."
    )
    outdated_count = models.IntegerField(
        default=0,
        help_text="Flatpaks that have an update available (any remote)."
    )
    commit_outdated_count = models.IntegerField(
        default=0,
        help_text="Managed flatpaks whose deployed commit differs from the server's published commit."
    )
    lockdown = models.BooleanField(
        default=False,
        help_text="When enabled, the client is instructed to disable network access on next check-in."
    )
    installed_flatpaks = models.JSONField(
        default=list,
        help_text="All installed flatpaks: [{app_id, version, origin}, ...]."
    )
    foreign_flatpaks = models.JSONField(
        default=list,
        help_text="Flatpaks from non-managed remotes: [{app_id, version, origin}, ...]."
    )
    outdated_flatpaks = models.JSONField(
        default=list,
        help_text="Flatpaks with available updates: [{app_id, current_version, new_version, origin}, ...]."
    )
    user_flatpaks = models.JSONField(
        default=list,
        help_text="Per-user installed flatpaks: [{username, installed: [...]}]."
    )
    tuxmigrate_facts = models.JSONField(
        default=list,
        help_text=(
            "TuxMigrate ansible facts from /etc/ansible/facts.d/: "
            "[{version, version_major, version_minor, version_patch, order, "
            "playbook, applied, applied_date}, ...]."
        ),
    )
    tuxmigrate_latest_version = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text="Highest TuxMigrate version applied on this client, e.g. '1.0.44'.",
    )
    organisations = models.ManyToManyField(
        'Organisation',
        blank=True,
        related_name='clients',
        help_text="Organisations this client belongs to.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['hostname']
        verbose_name = 'Client'
        verbose_name_plural = 'Clients'

    def __str__(self):
        return self.hostname


class VirtualMachine(models.Model):
    """
    Snapshot of a libvirt VM reported by a client's check-in agent.
    Rows are replaced wholesale on each check-in (stale rows for VMs no
    longer reported by the client are deleted by ClientCheckinView).
    """
    STATUS_CHOICES = [
        ('running', 'Running'),
        ('stopped', 'Stopped'),
    ]

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='virtual_machines')
    username = models.CharField(
        max_length=255,
        default='system',
        help_text="Owning account: 'system' for qemu:///system VMs, else the Linux username (qemu:///session).",
    )
    name = models.CharField(max_length=255)
    os_name = models.CharField(
        max_length=255, blank=True, default='',
        help_text="Selected OS, derived from libosinfo metadata in the domain XML.",
    )
    memory_mb = models.IntegerField(default=0)
    disks = models.JSONField(
        default=list,
        help_text="[{target, source, capacity_bytes}, ...] — provisioned (virtual) size per disk.",
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='stopped')
    uptime_seconds = models.IntegerField(
        null=True, blank=True,
        help_text="Seconds since the VM's qemu process started; null when stopped.",
    )
    state_changed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When this VM's running/stopped status last changed, as first observed by the server.",
    )
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['username', 'name']
        unique_together = [['client', 'username', 'name']]
        verbose_name = 'Virtual Machine'
        verbose_name_plural = 'Virtual Machines'

    def __str__(self):
        return f"{self.name} ({self.client.hostname})"

    @property
    def total_disk_bytes(self):
        return sum(d.get('capacity_bytes') or 0 for d in (self.disks or []))

    @property
    def memory_display(self):
        if self.memory_mb and self.memory_mb >= 1024:
            gb = self.memory_mb / 1024
            return f"{gb:.0f} GB" if gb == int(gb) else f"{gb:.1f} GB"
        return f"{self.memory_mb} MB"

    @property
    def uptime_display(self):
        if self.status != 'running' or not self.uptime_seconds:
            return ''
        days, rem = divmod(self.uptime_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, _ = divmod(rem, 60)
        parts = [p for p in (f"{days}d" if days else '', f"{hours}h" if hours else '',
                             f"{minutes}m" if not days and minutes else '') if p]
        return ' '.join(parts) or '<1m'


class AppUsageObservation(models.Model):
    """A client's observed installed Flatpak during a check-in."""

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='app_usage_observations')
    app_id = models.CharField(max_length=255, db_index=True)
    version = models.CharField(max_length=255, blank=True)
    branch = models.CharField(max_length=100, blank=True)
    origin = models.CharField(max_length=500, blank=True)
    commit = models.CharField(max_length=255, blank=True)
    observed_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-observed_at']
        indexes = [
            models.Index(fields=['app_id', '-observed_at']),
            models.Index(fields=['client', '-observed_at']),
        ]
