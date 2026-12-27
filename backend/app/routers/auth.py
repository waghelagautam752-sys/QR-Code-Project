"""Authentication endpoints for Envision."""

import secrets
from fastapi import APIRouter, Depends, HTTPException, Request, status

from ..config import Settings
from ..db import Database, DuplicateRecordError
from ..rate_limit import limiter
from ..schemas import (
    CollegeOption,
    LoginRequest,
    LoginResponse,
    StudentRegisterRequest,
    UserProfile,
)
from ..security import (
    AuthenticatedUser,
    create_access_token,
    get_app_settings,
    get_current_user,
    get_db,
    hash_password,
    validate_college_email,
    verify_password,
)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


@router.post("/login", response_model=LoginResponse)
@limiter.limit("30/minute")
def login(
    request: Request,
    payload: LoginRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LoginResponse:
    email = validate_college_email(payload.email)
    with db.connection() as conn:
        user = conn.fetchone(
            """
            SELECT u.id, u.email, u.full_name, u.password_hash, u.role, u.is_active,
                   c.name AS college_name
            FROM users u
            LEFT JOIN colleges c ON c.id = u.college_id
            WHERE LOWER(u.email) = LOWER(?)
            """,
            (email,),
        )
    if user is None or not bool(user["is_active"]) or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    token = create_access_token(
        user_id=int(user["id"]),
        role=user["role"],
        email=user["email"],
        settings=settings,
    )
    return LoginResponse(
        access_token=token,
        user=UserProfile(
            id=int(user["id"]),
            email=user["email"],
            full_name=user["full_name"],
            role=user["role"],
            college_name=user["college_name"],
        ),
    )


@router.get("/me", response_model=UserProfile)
def me(user: AuthenticatedUser = Depends(get_current_user)) -> UserProfile:
    return UserProfile(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=user.role,  # type: ignore[arg-type]
        college_name=user.college_name,
    )


@router.get("/colleges", response_model=list[CollegeOption])
def list_colleges(db: Database = Depends(get_db)) -> list[CollegeOption]:
    with db.connection() as conn:
        rows = conn.fetchall("SELECT id, name, code FROM colleges ORDER BY name ASC")
    return [CollegeOption(id=int(r["id"]), name=r["name"], code=r["code"]) for r in rows]


@router.post("/register", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("60/minute")
def register_student(
    request: Request,
    payload: StudentRegisterRequest,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LoginResponse:
    email = validate_college_email(payload.email)
    with db.transaction() as conn:
        college = conn.fetchone("SELECT id, name, code FROM colleges WHERE id = ?", (payload.college_id,))
        if college is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="College not found")

        qr_token = f"ENV-{college['code']}-{secrets.token_hex(3).upper()}"
        pw_hash = hash_password(payload.password)
        try:
            user_id = conn.insert_and_get_id(
                """
                INSERT INTO users (email, full_name, password_hash, role, college_id, qr_token)
                VALUES (?, ?, ?, 'student', ?, ?)
                """,
                (email, payload.full_name.strip(), pw_hash, int(college["id"]), qr_token),
            )
        except DuplicateRecordError:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email is already registered")

    token = create_access_token(user_id=user_id, role="student", email=email, settings=settings)
    return LoginResponse(
        access_token=token,
        user=UserProfile(
            id=user_id,
            email=email,
            full_name=payload.full_name.strip(),
            role="student",
            college_name=college["name"],
        ),
    )
