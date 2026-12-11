from pydantic import BaseModel, EmailStr, Field
from uuid import UUID


class UserCreate(BaseModel):
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    phone: str | None = Field(default=None, max_length=30)

class UserResponse(BaseModel):
    id: UUID
    first_name: str
    last_name: str | None
    email: EmailStr
    phone: str | None
    is_active: bool
    is_verified: bool
    
class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)