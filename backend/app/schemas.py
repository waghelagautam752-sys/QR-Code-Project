"""Pydantic v2 request and response schemas covering all API_CONTRACT endpoints."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_PHONE_RE = re.compile(r"^[0-9+\-\s()]{7,20}$")

UserRole = Literal["student", "volunteer", "admin"]
ParticipationResult = Literal["winner", "participant"]
OTPChannel = Literal["telegram", "email", "dev"]
OTPPurpose = Literal["register", "login", "reset"]
AdjustmentAction = Literal["VERIFY", "CORRECT_SCORE", "REVERSE", "RESTORE"]
ResetScope = Literal["scores_only", "users_only", "full_reset"]


def _clean_required_str(value: str, field_name: str, min_len: int = 1) -> str:
    cleaned = value.strip()
    if len(cleaned) < min_len:
        raise ValueError(f"{field_name} must be at least {min_len} non-whitespace characters")
    return cleaned


def _validate_email_str(value: str) -> str:
    cleaned = value.strip().lower()
    if len(cleaned) > 255 or not _EMAIL_RE.match(cleaned):
        raise ValueError("Please enter a valid email address")
    return cleaned


def _validate_optional_phone(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Phone number must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 20 or not _PHONE_RE.match(cleaned):
        raise ValueError(
            "Please enter a valid phone number (7-20 characters: digits, +, -, spaces, parentheses)"
        )
    return cleaned


class StrictSchema(BaseModel):
    """Base schema with whitespace normalization and strict Pydantic v2 config."""

    model_config = ConfigDict(str_strip_whitespace=False, from_attributes=True)


# ---------------------------------------------------------------------------
# Errors, Health & Pre-Auth Challenge
# ---------------------------------------------------------------------------
class ErrorDetail(StrictSchema):
    code: str
    message: str
    requestId: str


class ErrorEnvelope(StrictSchema):
    error: ErrorDetail


class AuditModeState(StrictSchema):
    enabled: bool = False
    read_only_freeze: bool = False
    updated_at: Optional[str] = None
    updated_by: Optional[int] = None


class HealthResponse(StrictSchema):
    status: Literal["ok", "degraded", "error"]
    database: str
    storage: str
    cache: str
    audit_mode: AuditModeState
    project: str = "Envision"
    serverless_polling: bool = False


class ChallengeResponse(StrictSchema):
    challenge_id: str
    prefix: str
    difficulty: int = Field(..., ge=0, le=32)
    expires_at: int
    signature: str
    challenge_token: str = ""
    turnstile_site_key: str = ""


# ---------------------------------------------------------------------------
# Authentication, Sessions & OTP (`/api/auth`)
# ---------------------------------------------------------------------------
class OTPRequest(StrictSchema):
    target: str = Field(..., min_length=2, max_length=255)
    channel: OTPChannel
    purpose: OTPPurpose
    challenge_token: Optional[str] = Field(default=None, max_length=2048)
    pow_nonce: Optional[str] = Field(default=None, max_length=128)

    @field_validator("target")
    @classmethod
    def validate_target(cls, v: str) -> str:
        return _clean_required_str(v, "target", min_len=2)


class OTPRequestResponse(StrictSchema):
    sent: bool = True
    channel: OTPChannel
    expires_in_s: int = 300


class OTPVerifyRequest(StrictSchema):
    target: str = Field(..., min_length=2, max_length=255)
    purpose: OTPPurpose
    code: str = Field(..., min_length=4, max_length=12)

    @field_validator("target")
    @classmethod
    def validate_target(cls, v: str) -> str:
        return _clean_required_str(v, "target", min_len=2)

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        return _clean_required_str(v, "code", min_len=4)


class OTPVerifyResponse(StrictSchema):
    verified: bool = True
    verification_token: str


class CollegeOption(StrictSchema):
    id: int
    name: str
    code: str
    cc_code: Optional[str] = None
    is_custom: bool = False


class CCCodeOption(StrictSchema):
    id: int
    code: str
    college_name: str = ""
    is_active: bool = True


class CollegesListResponse(StrictSchema):
    colleges: list[CollegeOption]
    cc_codes: list[CCCodeOption] = Field(default_factory=list)


class StudentRegisterRequest(StrictSchema):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=20)
    college_id: Optional[int] = Field(default=None, gt=0)
    custom_college_name: Optional[str] = Field(default=None, max_length=255)
    cc_code: Optional[str] = Field(default=None, max_length=64)
    custom_cc_name: Optional[str] = Field(default=None, max_length=255)
    otp_verification_token: Optional[str] = Field(default=None, max_length=512)
    challenge_token: Optional[str] = Field(default=None, max_length=2048)
    pow_nonce: Optional[str] = Field(default=None, max_length=128)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        return _clean_required_str(v, "full_name", min_len=2)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return _clean_required_str(v, "password", min_len=8)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_str(v)

    @field_validator("phone", mode="before")
    @classmethod
    def validate_phone(cls, v: Any) -> Optional[str]:
        return _validate_optional_phone(v)

    @field_validator("custom_college_name", "cc_code", "custom_cc_name")
    @classmethod
    def strip_optional_text(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None

    @model_validator(mode="after")
    def validate_college_selection(self) -> "StudentRegisterRequest":
        if self.college_id is None and not self.custom_college_name:
            raise ValueError("Either college_id or custom_college_name must be provided")
        return self


class LoginRequest(StrictSchema):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=255)
    totp_code: Optional[str] = Field(default=None, min_length=6, max_length=12)
    challenge_token: Optional[str] = Field(default=None, max_length=2048)
    pow_nonce: Optional[str] = Field(default=None, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_str(v)

    @field_validator("totp_code")
    @classmethod
    def validate_totp_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip().replace(" ", "")
        if not cleaned.isdigit() or len(cleaned) != 6:
            raise ValueError("totp_code must be a 6-digit code")
        return cleaned


class UserProfile(StrictSchema):
    id: int
    email: str
    full_name: str
    phone: Optional[str] = None
    role: UserRole
    college_id: Optional[int] = None
    college_name: Optional[str] = None
    cc_code: Optional[str] = None
    custom_college_name: Optional[str] = None
    custom_cc_name: Optional[str] = None
    is_active: bool = True
    has_totp: bool = False


class LoginResponse(StrictSchema):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 900
    user: UserProfile


class RefreshResponse(StrictSchema):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 900


class LogoutResponse(StrictSchema):
    signed_out: bool = True


# ---------------------------------------------------------------------------
# Student Portal (`/api/students`)
# ---------------------------------------------------------------------------
class StudentProfileResponse(StrictSchema):
    id: Optional[int] = None
    student_name: str
    email: str
    phone: Optional[str] = None
    college_id: Optional[int] = None
    college_name: str
    cc_code: Optional[str] = None
    total_points: int = 0


class StudentQRResponse(StrictSchema):
    student_name: str
    college_name: str
    qr_token: str
    issued_at: str = ""
    expires_at: str = ""
    refresh_after_s: int = 30


class StudentParticipationItem(StrictSchema):
    participation_id: Optional[int] = None
    game_id: Optional[int] = None
    game_name: str
    result: ParticipationResult
    points_earned: int
    is_valid: bool = True
    created_at: str


class StudentParticipationListResponse(StrictSchema):
    student_name: str
    college_name: str
    total_points: int = 0
    participations: list[StudentParticipationItem]


# ---------------------------------------------------------------------------
# Volunteer Operations (`/api/volunteer`)
# ---------------------------------------------------------------------------
class AssignedGameItem(StrictSchema):
    game_id: int
    game_name: str
    category: str
    description: str
    winner_points: int = 10
    participant_points: int = 5


class AdminGameItem(AssignedGameItem):
    is_active: bool = True
    volunteer_count: int = 0
    participation_count: int = 0


class AdminGameCreateRequest(StrictSchema):
    name: str = Field(..., min_length=2, max_length=120)
    category: str = Field(default="General", max_length=60)
    description: str = Field(default="", max_length=500)
    winner_points: int = Field(default=10, ge=0, le=1000)
    participant_points: int = Field(default=5, ge=0, le=1000)
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _clean_required_str(v, "name", min_len=2)


class AdminGameUpdateRequest(StrictSchema):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    category: Optional[str] = Field(default=None, max_length=60)
    description: Optional[str] = Field(default=None, max_length=500)
    winner_points: Optional[int] = Field(default=None, ge=0, le=1000)
    participant_points: Optional[int] = Field(default=None, ge=0, le=1000)
    is_active: Optional[bool] = None


class VolunteerProfileResponse(StrictSchema):
    id: int
    full_name: str
    email: str
    role: Literal["volunteer"] = "volunteer"
    assigned_games: list[AssignedGameItem] = Field(default_factory=list)
    locked: bool = True


class QRVerifyRequest(StrictSchema):
    qr_token: str = Field(..., min_length=3, max_length=512)
    game_id: int = Field(..., gt=0)

    @field_validator("qr_token")
    @classmethod
    def validate_qr_token(cls, v: str) -> str:
        return _clean_required_str(v, "qr_token", min_len=3)


class QRVerifyResponse(StrictSchema):
    valid: bool
    eligible: bool
    student_id: Optional[int] = None
    student_name: Optional[str] = None
    college_name: Optional[str] = None
    game_id: int
    game_name: str
    already_participated: bool = False
    existing_result: Optional[ParticipationResult] = None
    message: str


class ParticipationSubmitRequest(StrictSchema):
    qr_token: str = Field(..., min_length=3, max_length=512)
    game_id: int = Field(..., gt=0)
    result: ParticipationResult
    idempotency_key: Optional[str] = Field(default=None, min_length=4, max_length=128)
    notes: str = Field(default="", max_length=500)

    @field_validator("qr_token")
    @classmethod
    def validate_qr_token(cls, v: str) -> str:
        return _clean_required_str(v, "qr_token", min_len=3)

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _clean_required_str(v, "idempotency_key", min_len=4)


class ParticipationSubmitResponse(StrictSchema):
    participation_id: int
    student_name: str
    college_name: str
    game_name: str
    result: ParticipationResult
    points_awarded: int
    idempotent_replay: bool = False
    message: str


class VolunteerHistoryItem(StrictSchema):
    """Privacy-restricted volunteer history row (omits email and college PII)."""

    participation_id: int
    student_name: str
    game_name: str
    result: ParticipationResult
    points_awarded: int
    is_valid: bool
    created_at: str


class VolunteerHistoryResponse(StrictSchema):
    items: list[VolunteerHistoryItem]


# ---------------------------------------------------------------------------
# Admin Control Plane (`/api/admin`)
# ---------------------------------------------------------------------------
class CollegeScoreItem(StrictSchema):
    college_id: int
    college_name: str
    college_code: str
    cc_code: Optional[str] = None
    total_points: int
    total_participating_students: int
    total_game_participations: int
    rank: int


class CollegeLeaderboardResponse(StrictSchema):
    colleges: list[CollegeScoreItem]
    cached: bool = False


class WinnerDeterminationResponse(StrictSchema):
    status: Literal["winner_declared", "tie", "no_scores"]
    is_tie: bool
    highest_points: int
    winning_college: Optional[CollegeScoreItem] = None
    tied_colleges: list[CollegeScoreItem] = Field(default_factory=list)
    tie_breaking_rule: str
    message: str


class VolunteerScanCountItem(StrictSchema):
    volunteer_id: int
    volunteer_name: str
    total_scans: int
    valid_scans: int = 0
    submitted_count: int = 0


class AdminDashboardSummary(StrictSchema):
    total_participating_colleges: int
    total_registered_students: int
    total_games: int
    total_participation_records: int
    total_points_distributed: int
    current_leading_colleges: list[CollegeScoreItem] = Field(default_factory=list)
    is_tie: bool = False
    winner_status: WinnerDeterminationResponse
    college_leaderboard: list[CollegeScoreItem]
    volunteer_scan_counts: list[VolunteerScanCountItem] = Field(default_factory=list)
    cached: bool = False


class IndividualParticipationRecord(StrictSchema):
    participation_id: int
    student_id: int
    student_name: str
    student_email: str = ""
    college_name: str
    game_id: int
    game_name: str
    result: ParticipationResult
    points: int
    is_valid: bool
    volunteer_name: str
    adjustment_count: int = 0
    notes: str = ""
    created_at: str
    updated_at: str


class AdminIndividualRecordsResponse(StrictSchema):
    items: list[IndividualParticipationRecord] = Field(default_factory=list)
    records: list[IndividualParticipationRecord] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50


class ParticipationAdjustRequest(StrictSchema):
    action: AdjustmentAction
    result: Optional[ParticipationResult] = None
    reason: str = Field(..., min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        return _clean_required_str(v, "reason", min_len=3)

    @model_validator(mode="after")
    def validate_correct_score_result(self) -> "ParticipationAdjustRequest":
        if self.action == "CORRECT_SCORE" and self.result is None:
            raise ValueError("result is required when action is CORRECT_SCORE")
        return self


class ParticipationCorrectionRequest(StrictSchema):
    is_valid: Optional[bool] = None
    result: Optional[ParticipationResult] = None
    notes: Optional[str] = Field(default=None, max_length=500)
    reason: Optional[str] = Field(default=None, min_length=3, max_length=500)


class AdminCollegeCreateRequest(StrictSchema):
    name: str = Field(..., min_length=2, max_length=255)
    code: str = Field(..., min_length=2, max_length=64)
    cc_code: Optional[str] = Field(default=None, max_length=64)
    approved: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _clean_required_str(v, "name", min_len=2)

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        cleaned = v.strip().upper()
        if not _CODE_RE.match(cleaned):
            raise ValueError("code must be 2-64 alphanumeric, underscore, or hyphen characters")
        return cleaned


class AdminCollegeUpdateRequest(StrictSchema):
    name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    code: Optional[str] = Field(default=None, min_length=2, max_length=64)
    cc_code: Optional[str] = Field(default=None, max_length=64)
    approved: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        return _clean_required_str(v, "name", min_len=2) if v is not None else None

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip().upper()
        if not _CODE_RE.match(cleaned):
            raise ValueError("code must be 2-64 alphanumeric, underscore, or hyphen characters")
        return cleaned


class AdminCCCodeCreateRequest(StrictSchema):
    code: str = Field(..., min_length=2, max_length=64)
    college_name: str = Field(default="", max_length=255)
    is_active: bool = True

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        cleaned = v.strip().upper()
        if not _CODE_RE.match(cleaned):
            raise ValueError("CC code must be 2-64 alphanumeric, underscore, or hyphen characters")
        return cleaned


class AdminCCCodeUpdateRequest(StrictSchema):
    college_name: Optional[str] = Field(default=None, max_length=255)
    is_active: Optional[bool] = None


class AdminCreateUserRequest(StrictSchema):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=8, max_length=255)
    role: Literal["student", "volunteer"]
    college_id: Optional[int] = Field(default=None, gt=0)
    custom_college_name: Optional[str] = Field(default=None, max_length=255)
    cc_code: Optional[str] = Field(default=None, max_length=64)
    custom_cc_name: Optional[str] = Field(default=None, max_length=255)
    game_ids: list[int] = Field(default_factory=list, max_length=100)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        return _clean_required_str(v, "full_name", min_len=2)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        return _clean_required_str(v, "password", min_len=8)

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        return _validate_email_str(v)

    @field_validator("game_ids")
    @classmethod
    def validate_game_ids(cls, v: list[int]) -> list[int]:
        if any(gid <= 0 for gid in v):
            raise ValueError("All game_ids must be positive integers")
        return list(dict.fromkeys(v))

    @model_validator(mode="after")
    def validate_role_requirements(self) -> "AdminCreateUserRequest":
        if self.role == "student" and self.college_id is None and not (self.custom_college_name or "").strip():
            raise ValueError("Students require college_id or custom_college_name")
        return self


class AdminCreateUserResponse(StrictSchema):
    id: int
    email: str
    full_name: str
    role: Literal["student", "volunteer"]
    college_id: Optional[int] = None
    college_name: Optional[str] = None
    static_qr_code: Optional[str] = None
    qr_token: Optional[str] = None
    cc_code: Optional[str] = None
    assigned_game_ids: list[int] = Field(default_factory=list)
    is_active: bool = True


class AdminUpdateUserRequest(StrictSchema):
    full_name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    email: Optional[str] = Field(default=None, min_length=3, max_length=255)
    password: Optional[str] = Field(default=None, min_length=8, max_length=255)
    college_id: Optional[int] = Field(default=None, gt=0)
    custom_college_name: Optional[str] = Field(default=None, max_length=255)
    cc_code: Optional[str] = Field(default=None, max_length=64)
    is_active: Optional[bool] = None
    custom_cc_name: Optional[str] = Field(default=None, max_length=255)
    game_ids: Optional[list[int]] = Field(default=None, max_length=100)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: Optional[str]) -> Optional[str]:
        return _clean_required_str(v, "full_name", min_len=2) if v is not None else None

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: Optional[str]) -> Optional[str]:
        return _validate_email_str(v) if v is not None else None

    @field_validator("game_ids")
    @classmethod
    def validate_game_ids(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        if v is None:
            return None
        if any(gid <= 0 for gid in v):
            raise ValueError("All game_ids must be positive integers")
        return list(dict.fromkeys(v))


class AdminUserDirectoryItem(StrictSchema):
    id: int
    email: str
    full_name: str
    role: UserRole
    phone: Optional[str] = None
    college_id: Optional[int] = None
    college_name: Optional[str] = None
    cc_code: Optional[str] = None
    static_qr_code: Optional[str] = None
    assigned_game_ids: list[int] = Field(default_factory=list)
    assigned_game_names: list[str] = Field(default_factory=list)
    is_active: bool = True
    created_at: str = ""


class AdminUsersListResponse(StrictSchema):
    users: list[AdminUserDirectoryItem]
    total: int = 0


class CSVImportRowError(StrictSchema):
    row_number: int
    email: str = ""
    error: str


class CSVImportResponse(StrictSchema):
    total_rows: int
    created_count: int
    skipped_count: int
    error_count: int
    errors: list[CSVImportRowError] = Field(default_factory=list)


class AuditLogItem(StrictSchema):
    id: int
    request_id: str = ""
    actor_id: Optional[int] = None
    actor_name: Optional[str] = None
    actor_role: str = "anonymous"
    action: str
    entity_type: str
    entity_id: Optional[int | str] = None
    outcome: str = "success"
    reason_code: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class AuditLogsResponse(StrictSchema):
    items: list[AuditLogItem]
    next_cursor: Optional[int] = None
    volunteer_scan_summary: list[VolunteerScanCountItem] = Field(default_factory=list)


class AuditModeUpdateRequest(StrictSchema):
    enabled: bool
    read_only_freeze: bool


class AuditModeResponse(StrictSchema):
    enabled: bool
    read_only_freeze: bool
    updated_by: Optional[int] = None
    updated_at: Optional[str] = None


class AdminBootstrapResponse(StrictSchema):
    colleges: list[Any] = Field(default_factory=list)
    games: list[AdminGameItem] = Field(default_factory=list)
    cc_codes: list[CCCodeOption] = Field(default_factory=list)
    dashboard: Optional[AdminDashboardSummary] = None
    audit_mode: AuditModeResponse
    health_summary: dict[str, Any] = Field(default_factory=dict)


class TOTPSetupResponse(StrictSchema):
    secret: str
    otpauth_uri: str
    issuer: str


class TOTPConfirmRequest(StrictSchema):
    code: str = Field(..., min_length=6, max_length=12)

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        cleaned = v.strip().replace(" ", "")
        if not cleaned.isdigit() or len(cleaned) != 6:
            raise ValueError("code must be a 6-digit TOTP code")
        return cleaned


class TOTPConfirmResponse(StrictSchema):
    enabled: bool = True


# ---------------------------------------------------------------------------
# Real-Time `Live Graph` (`/api/live`)
# ---------------------------------------------------------------------------
class VelocityPoint(StrictSchema):
    bucket: str
    count: int
    points: int


class GameTurnoutItem(StrictSchema):
    game_id: int
    game_name: str
    total_count: int
    winner_count: int
    participant_count: int


class StatusBreakdown(StrictSchema):
    valid_count: int
    reversed_count: int
    winner_count: int
    participant_count: int


class LiveGraphSnapshot(StrictSchema):
    generated_at: str
    winner_status: WinnerDeterminationResponse
    college_leaderboard: list[CollegeScoreItem]
    participation_velocity: list[VelocityPoint] = Field(default_factory=list)
    game_turnout: list[GameTurnoutItem] = Field(default_factory=list)
    status_breakdown: StatusBreakdown


# ---------------------------------------------------------------------------
# High-Safety `Reset` Console (`/api/admin/reset`)
# ---------------------------------------------------------------------------
class ResetCounts(StrictSchema):
    colleges: int
    students: int
    volunteers: int
    games: int
    participations: int
    score_adjustments: int
    qr_scan_events: int


class ResetSnapshotItem(StrictSchema):
    id: int
    scope: ResetScope
    backup_filename: str
    backup_sha256: str
    executed_by: int
    created_at: str


class ResetOverviewResponse(StrictSchema):
    students: list[AdminUserDirectoryItem]
    volunteers: list[AdminUserDirectoryItem]
    counts: ResetCounts
    recent_snapshots: list[ResetSnapshotItem] = Field(default_factory=list)


class ResetExecuteRequest(StrictSchema):
    scope: ResetScope
    password: str = Field(..., min_length=1, max_length=255)
    totp_code: Optional[str] = Field(default=None, max_length=12)
    confirmation_phrase: str = Field(..., min_length=1, max_length=100)

    @field_validator("totp_code")
    @classmethod
    def validate_totp_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip().replace(" ", "")
        if not cleaned.isdigit() or len(cleaned) != 6:
            raise ValueError("totp_code must be a 6-digit code")
        return cleaned

    @field_validator("confirmation_phrase")
    @classmethod
    def validate_phrase_non_empty(cls, v: str) -> str:
        return _clean_required_str(v, "confirmation_phrase", min_len=1)

    @model_validator(mode="after")
    def validate_confirmation_phrase(self) -> "ResetExecuteRequest":
        # Exact confirmation phrase is enforced in reset_service.execute_reset with audit logging and 400 status.
        return self


class ResetExecuteResponse(StrictSchema):
    executed: bool = True
    scope: ResetScope
    backup_filename: str
    backup_sha256: str
    deleted_counts: dict[str, int] = Field(default_factory=dict)
    executed_at: str
