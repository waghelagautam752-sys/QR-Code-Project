"""Pydantic request and response schemas for Envision."""

from typing import Literal, Optional
from pydantic import BaseModel, Field


# --- Auth ---
class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=255)


class UserProfile(BaseModel):
    id: int
    email: str
    full_name: str
    role: Literal["student", "volunteer", "admin"]
    college_name: Optional[str] = None


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserProfile


class CollegeOption(BaseModel):
    id: int
    name: str
    code: str


class StudentRegisterRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=255)
    college_id: int = Field(..., gt=0)


class AdminCreateUserRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=255)
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=255)
    role: Literal["student", "volunteer"]
    college_id: Optional[int] = Field(default=None, gt=0)
    game_ids: list[int] = Field(default_factory=list)


class AdminCreateUserResponse(BaseModel):
    id: int
    email: str
    full_name: str
    role: Literal["student", "volunteer"]
    college_name: Optional[str] = None
    qr_token: Optional[str] = None
    assigned_game_ids: list[int] = []


# --- Student Dashboard (Strict Personal Scope Only) ---
class StudentProfileResponse(BaseModel):
    student_name: str
    college_name: str
    email: str


class StudentQRResponse(BaseModel):
    student_name: str
    college_name: str
    qr_token: str


class StudentParticipationItem(BaseModel):
    game_name: str
    result: Literal["Winner", "Participated"]
    points_earned: int
    recorded_at: str


class StudentParticipationListResponse(BaseModel):
    student_name: str
    college_name: str
    participations: list[StudentParticipationItem]


# --- Volunteer Dashboard ---
class AssignedGameItem(BaseModel):
    game_id: int
    game_name: str
    category: str
    description: str


class QRVerifyRequest(BaseModel):
    qr_token: str = Field(..., min_length=3, max_length=128)
    game_id: int = Field(..., gt=0)


class QRVerifyResponse(BaseModel):
    valid: bool
    eligible: bool
    student_name: Optional[str] = None
    college_name: Optional[str] = None
    game_id: int
    game_name: str
    already_participated: bool = False
    existing_result: Optional[Literal["Winner", "Participated"]] = None
    message: str


class ParticipationSubmitRequest(BaseModel):
    qr_token: str = Field(..., min_length=3, max_length=128)
    game_id: int = Field(..., gt=0)
    result: Literal["winner", "participant"]
    idempotency_key: str = Field(..., min_length=4, max_length=128)
    notes: str = Field(default="", max_length=500)


class ParticipationSubmitResponse(BaseModel):
    participation_id: int
    student_name: str
    college_name: str
    game_name: str
    result: Literal["Winner", "Participated"]
    points_awarded: int
    idempotent_replay: bool = False
    message: str


# --- Admin Dashboard (Competition Rankings, Scores, Auditing, Winner) ---
class CollegeScoreItem(BaseModel):
    college_id: int
    college_name: str
    college_code: str
    total_points: int
    total_participating_students: int
    total_game_participations: int
    rank: int


class CollegeLeaderboardResponse(BaseModel):
    colleges: list[CollegeScoreItem]
    cached: bool = False


class IndividualParticipationRecord(BaseModel):
    participation_id: int
    student_id: int
    student_name: str
    student_email: str
    college_name: str
    game_id: int
    game_name: str
    result: Literal["winner", "participant"]
    points: int
    is_valid: bool
    volunteer_name: str
    notes: str
    created_at: str
    updated_at: str


class AdminIndividualRecordsResponse(BaseModel):
    records: list[IndividualParticipationRecord]


class WinnerDeterminationResponse(BaseModel):
    status: Literal["winner_declared", "tie", "no_scores"]
    is_tie: bool
    highest_points: int
    winning_college: Optional[CollegeScoreItem] = None
    tied_colleges: list[CollegeScoreItem] = []
    tie_breaking_rule: str
    message: str


class AdminDashboardSummary(BaseModel):
    total_participating_colleges: int
    total_registered_students: int
    total_games: int
    total_participation_records: int
    total_points_distributed: int
    current_leading_colleges: list[CollegeScoreItem]
    is_tie: bool
    winner_status: WinnerDeterminationResponse
    college_leaderboard: list[CollegeScoreItem]
    cached: bool = False


class ParticipationCorrectionRequest(BaseModel):
    is_valid: Optional[bool] = None
    result: Optional[Literal["winner", "participant"]] = None
    notes: Optional[str] = Field(default=None, max_length=500)


class AuditLogItem(BaseModel):
    id: int
    actor_name: Optional[str]
    action: str
    entity_type: str
    entity_id: Optional[int]
    details: dict
    created_at: str
