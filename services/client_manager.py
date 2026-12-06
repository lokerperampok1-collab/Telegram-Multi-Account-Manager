import io
import os
import re
import uuid
import json
import random
import zipfile
import base64
import asyncio
from datetime import datetime, timezone
from typing import Dict, Any, Optional
import qrcode
from PIL import Image

from telethon import TelegramClient, password as pwd_mod
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import ImportChatInviteRequest, CheckChatInviteRequest
from telethon.tl.functions.account import (
    UpdateProfileRequest,
    GetPasswordRequest,
    GetPasswordSettingsRequest,
    ResetPasswordRequest,
    DeclinePasswordResetRequest,
    GetAuthorizationsRequest,
    ResetAuthorizationRequest
)
from telethon.tl.functions.contacts import GetContactsRequest, DeleteContactsRequest, ResetSavedRequest, AddContactRequest
from telethon.tl.types import account as account_types, ChatInviteAlready, ChatInvite, InputUser
from telethon.tl.functions.photos import UploadProfilePhotoRequest
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneNumberInvalidError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    UserAlreadyParticipantError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    ChannelPrivateError,
    ChannelInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    PeerFloodError,
    UserDeactivatedError,
    UserDeactivatedBanError,
    AuthKeyUnregisteredError,
    SessionRevokedError,
    FloodWaitError,
    ChatWriteForbiddenError,
    UserBannedInChannelError,
    SlowModeWaitError,
    FreshResetAuthorisationForbiddenError,
    AuthKeyDuplicatedError,
    AuthKeyInvalidError,
    SessionExpiredError,
    SecurityError
)

from config import settings
from services.encryption import encryption_service
from database.models import TelegramAccountModel

def is_session_dead_or_revoked(e: Exception) -> bool:
    """Checks whether an exception indicates that the Telegram session AuthKey is permanently revoked/dead."""
    dead_classes = (
        AuthKeyUnregisteredError,
        AuthKeyDuplicatedError,
        AuthKeyInvalidError,
        SessionRevokedError,
        SessionExpiredError,
        UserDeactivatedError,
        UserDeactivatedBanError,
        SecurityError
    )
    if isinstance(e, dead_classes):
        return True
    msg = str(e).lower()
    dead_keywords = [
        "can no longer be used",
        "authorization key (session file) was used under two different ip addresses",
        "authorization key was used under two different ip addresses",
        "auth key is unregistered",
        "the key is not registered in the system",
        "session is revoked",
        "session expired",
        "user_deactivated",
        "user_deactivated_ban"
    ]
    return any(k in msg for k in dead_keywords)

def is_account_frozen_error(e: Exception) -> bool:
    """Checks whether an exception indicates the Telegram account is frozen/read-only."""
    err_name = type(e).__name__.lower()
    err_msg = str(e).lower()
    if "frozen" in err_name:
        return True
    return any(k in err_msg for k in (
        "frozen_method_invalid",
        "frozen_participant_missing",
        "account is frozen",
    ))

class ClientManager:
    """Singleton to manage Telethon clients, login sessions, and connections."""
    
    def __init__(self):
        self._active_clients: Dict[int, TelegramClient] = {}
        self._pending_logins: Dict[str, Dict[str, Any]] = {}
        self._pending_qr_logins: Dict[str, Dict[str, Any]] = {}
        # Cancellation system: tracks running operations and cancel requests
        self._running_operations: Dict[str, str] = {}  # op_id -> description
        self._cancel_requested: set = set()  # set of op_ids to cancel

    def _start_operation(self, op_id: str, description: str):
        """Registers a new running operation."""
        self._running_operations[op_id] = description
        self._cancel_requested.discard(op_id)

    def _finish_operation(self, op_id: str):
        """Unregisters a completed operation."""
        self._running_operations.pop(op_id, None)
        self._cancel_requested.discard(op_id)

    def _is_cancelled(self, op_id: str) -> bool:
        """Checks if an operation has been requested to cancel."""
        return op_id in self._cancel_requested

    def request_cancel_all(self) -> dict:
        """Requests cancellation of all currently running operations."""
        cancelled = list(self._running_operations.keys())
        for op_id in cancelled:
            self._cancel_requested.add(op_id)
        return {
            "status": "success",
            "cancelled_count": len(cancelled),
            "operations": {k: v for k, v in self._running_operations.items() if k in cancelled}
        }

    def get_running_operations(self) -> dict:
        """Returns currently running operations."""
        return {
            "running": dict(self._running_operations),
            "count": len(self._running_operations)
        }

    async def _interruptible_sleep(self, seconds: float, op_id: Optional[str] = None):
        """Sleeps in small increments and breaks immediately if operation is cancelled."""
        if seconds <= 0:
            return
        elapsed = 0.0
        while elapsed < seconds:
            if op_id and self._is_cancelled(op_id):
                break
            step = min(0.3, seconds - elapsed)
            await asyncio.sleep(step)
            elapsed += step

    MAX_PARALLEL_WORKERS = max(1, int(os.getenv("MAX_PARALLEL_WORKERS", "60") or "60"))
    MAX_ACTIVE_CLIENTS = max(20, int(os.getenv("MAX_ACTIVE_CLIENTS", "150") or "150"))

    async def _register_active_client(self, account_id: int, client: TelegramClient):
        """Stores a connected client with LRU eviction so total open sockets never exceed OS/selector limits."""
        old_same = self._active_clients.pop(account_id, None)
        if old_same and old_same is not client:
            try:
                await old_same.disconnect()
            except Exception:
                pass
        self._active_clients[account_id] = client

        # Evict oldest idle clients if pool exceeds MAX_ACTIVE_CLIENTS (DB is_active stays True; auto-reconnects on demand)
        while len(self._active_clients) > self.MAX_ACTIVE_CLIENTS:
            oldest_id = next(iter(self._active_clients))
            if oldest_id == account_id:
                break
            evicted = self._active_clients.pop(oldest_id, None)
            if evicted:
                try:
                    await evicted.disconnect()
                except Exception:
                    pass

    async def _release_transient_client(self, account_id: int, was_connected: bool):
        """Disconnects a client that was only opened temporarily during a large bulk scan (keeps DB status intact)."""
        if was_connected:
            return
        cl = self._active_clients.pop(account_id, None)
        if cl:
            try:
                await cl.disconnect()
            except Exception:
                pass

    async def _run_parallel_bulk(
        self,
        op_prefix: str,
        description: str,
        items: list,
        worker_fn,
        delay_seconds: float = 0.0,
        cancel_row_fn=None,
    ) -> list[dict]:
        """Runs worker_fn(idx, item, op_id) concurrently with bounded worker pool and exception isolation."""
        op_id = f"{op_prefix}_{uuid.uuid4().hex[:8]}"
        self._start_operation(op_id, description)
        sem = asyncio.Semaphore(self.MAX_PARALLEL_WORKERS)

        async def _task(idx: int, item):
            async with sem:
                if delay_seconds > 0 and idx > 0:
                    await self._interruptible_sleep(idx * delay_seconds, op_id)
                if self._is_cancelled(op_id):
                    if cancel_row_fn:
                        return cancel_row_fn(idx, item)
                    return {
                        "account_id": item.get("id", 0) if isinstance(item, dict) else (item if isinstance(item, int) else 0),
                        "name": (item.get("display_name") or item.get("phone_number") or "—") if isinstance(item, dict) else "—",
                        "status": "cancelled",
                        "message": "Proses dihentikan oleh pengguna",
                    }
                try:
                    return await worker_fn(idx, item, op_id)
                except Exception as e:
                    acc_id = item.get("id", 0) if isinstance(item, dict) else (item if isinstance(item, int) else 0)
                    acc_name = (item.get("display_name") or item.get("phone_number") or f"Akun #{acc_id}") if isinstance(item, dict) else f"Akun #{acc_id}"
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "status": "error",
                        "badge": "Error",
                        "message": str(e),
                    }

        try:
            return list(await asyncio.gather(*(_task(idx, item) for idx, item in enumerate(items))))
        finally:
            self._finish_operation(op_id)

    def _get_credentials(self) -> tuple[int, str]:
        if not settings.API_ID or not settings.API_HASH:
            raise ValueError("API_ID and API_HASH are not configured in .env file! Please set them first.")
        return settings.API_ID, settings.API_HASH

    def _generate_qr_base64(self, url: str) -> str:
        """Generates a high-contrast base64 encoded PNG data URL of the QR code for instant smartphone camera scanning."""
        from qrcode.image.pil import PilImage
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
            image_factory=PilImage
        )
        qr.add_data(url)
        qr.make(fit=True)
        # High contrast black-on-white is standard for optical camera and Telegram QR scanner detection
        img = qr.make_image(fill_color="#000000", back_color="#ffffff")
        
        buffered = io.BytesIO()
        img.get_image().save(buffered, format="PNG")
        img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
        return f"data:image/png;base64,{img_str}"

    # ------------------ Phone Login Flow ------------------

    async def start_phone_login(self, phone: str, user_id: int) -> dict:
        """Initiates login with a phone number and sends OTP code."""
        api_id, api_hash = self._get_credentials()
        client = TelegramClient(StringSession(), api_id, api_hash)
        await client.connect()

        try:
            code_result = await client.send_code_request(phone)
            token = str(uuid.uuid4())
            self._pending_logins[token] = {
                "client": client,
                "phone": phone,
                "phone_code_hash": code_result.phone_code_hash,
                "user_id": user_id,
                "created_at": datetime.now(timezone.utc),
                "status": "code_sent"
            }
            return {
                "status": "success",
                "token": token,
                "phone": phone,
                "message": "OTP code sent to Telegram app or SMS"
            }
        except FloodWaitError as e:
            await client.disconnect()
            return {"status": "error", "error_type": "flood_wait", "seconds": e.seconds, "message": f"Too many attempts. Please wait {e.seconds} seconds."}
        except PhoneNumberInvalidError:
            await client.disconnect()
            return {"status": "error", "error_type": "invalid_phone", "message": "Phone number is invalid. Use international format (e.g. +62812345678)."}
        except Exception as e:
            await client.disconnect()
            return {"status": "error", "message": str(e)}

    async def verify_code(self, token: str, code: str) -> dict:
        """Verifies OTP code received on phone."""
        session_data = self._pending_logins.get(token)
        if not session_data:
            return {"status": "error", "message": "Login session expired or invalid"}

        client: TelegramClient = session_data["client"]
        phone = session_data["phone"]
        phone_code_hash = session_data["phone_code_hash"]
        user_id = session_data["user_id"]

        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
            # Login successful without 2FA
            return await self._finalize_login(token, client, user_id, phone, twofa_password=None, has_2fa=False)
        except SessionPasswordNeededError:
            session_data["status"] = "2fa_needed"
            return {
                "status": "2fa_required",
                "token": token,
                "message": "Two-Step Verification (2FA) password is required"
            }
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as e:
            return {"status": "error", "message": "Invalid or expired verification code"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def verify_2fa(self, token: str, password: str) -> dict:
        """Submits 2FA password to complete login and saves the 2FA password to database."""
        session_data = self._pending_logins.get(token)
        if not session_data:
            return {"status": "error", "message": "Login session expired or invalid"}

        client: TelegramClient = session_data["client"]
        user_id = session_data["user_id"]
        phone = session_data.get("phone")

        try:
            await client.sign_in(password=password)
            return await self._finalize_login(token, client, user_id, phone, twofa_password=password, has_2fa=True)
        except PasswordHashInvalidError:
            return {"status": "error", "message": "Incorrect 2FA password"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------ QR Code Login Flow ------------------

    async def start_qr_login(self, user_id: int) -> dict:
        """Initiates QR code login flow."""
        api_id, api_hash = self._get_credentials()
        client = TelegramClient(StringSession(), api_id, api_hash)
        await client.connect()

        try:
            qr_login = await client.qr_login()
            token = str(uuid.uuid4())
            qr_image_base64 = self._generate_qr_base64(qr_login.url)

            session_record = {
                "client": client,
                "qr_login": qr_login,
                "user_id": user_id,
                "status": "pending",
                "account_info": None,
                "created_at": datetime.now(timezone.utc)
            }
            self._pending_qr_logins[token] = session_record

            # Launch background waiting task
            asyncio.create_task(self._wait_for_qr_scan(token))

            return {
                "status": "success",
                "token": token,
                "qr_image": qr_image_base64,
                "expires_in": 30
            }
        except Exception as e:
            await client.disconnect()
            return {"status": "error", "message": str(e)}

    async def _wait_for_qr_scan(self, token: str):
        """Asynchronously waits for the user to scan the QR code."""
        record = self._pending_qr_logins.get(token)
        if not record:
            return

        client: TelegramClient = record["client"]
        qr_login = record["qr_login"]
        user_id = record["user_id"]

        try:
            # Wait up to 35 seconds for QR confirmation
            user = await qr_login.wait(timeout=35)
            # Finalize login (no 2FA required)
            res = await self._finalize_login(token, client, user_id, is_qr=True, twofa_password=None, has_2fa=False)
            record["status"] = res.get("status", "success")
            record["account_info"] = res
        except SessionPasswordNeededError:
            record["status"] = "2fa_needed"
            # Keep client alive for 2FA password input
            self._pending_logins[token] = {
                "client": client,
                "user_id": user_id,
                "phone": None,
                "status": "2fa_needed"
            }
        except asyncio.TimeoutError:
            record["status"] = "expired"
        except Exception as e:
            record["status"] = "failed"
            record["error"] = str(e)
            try:
                await client.disconnect()
            except Exception:
                pass

    async def get_qr_status(self, token: str) -> dict:
        """Polls the status of the QR login flow."""
        record = self._pending_qr_logins.get(token)
        if not record:
            return {"status": "not_found", "message": "QR login session not found"}
        
        status = record.get("status", "pending")
        response = {"status": status}
        if status == "success":
            response["account"] = record.get("account_info")
        elif status == "failed":
            response["message"] = record.get("error", "Login failed")
        elif status == "2fa_needed":
            response["token"] = token
            response["message"] = "2FA password is required"
        return response

    async def refresh_qr(self, token: str) -> dict:
        """Recreates QR code if expired."""
        record = self._pending_qr_logins.get(token)
        if not record:
            return {"status": "error", "message": "Session not found"}

        client: TelegramClient = record["client"]
        qr_login = record["qr_login"]

        try:
            await qr_login.recreate()
            qr_image_base64 = self._generate_qr_base64(qr_login.url)
            record["status"] = "pending"
            asyncio.create_task(self._wait_for_qr_scan(token))
            return {
                "status": "success",
                "token": token,
                "qr_image": qr_image_base64,
                "expires_in": 30
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------ Finalization & Helper ------------------

    async def _finalize_login(
        self,
        token: str,
        client: TelegramClient,
        user_id: int,
        phone: Optional[str] = None,
        is_qr: bool = False,
        twofa_password: Optional[str] = None,
        has_2fa: Optional[bool] = None
    ) -> dict:
        """Finalizes authorized client, saves encrypted StringSession and 2FA password to DB, registers client."""
        try:
            me = await client.get_me()
            session_str = client.session.save()
            encrypted_session = encryption_service.encrypt(session_str)

            display_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
            phone_number = phone or me.phone
            if phone_number and not phone_number.startswith("+"):
                phone_number = f"+{phone_number}"

            account_id, is_updated = await TelegramAccountModel.upsert(
                user_id=user_id,
                session_string=encrypted_session,
                phone_number=phone_number,
                display_name=display_name,
                username=me.username,
                telegram_id=me.id,
                is_active=True
            )

            # Save 2FA password if provided during login, or mark no_2fa if logged in without 2FA
            if twofa_password is not None:
                hint = None
                try:
                    pwd_info = await client(GetPasswordRequest())
                    hint = getattr(pwd_info, 'hint', None)
                except Exception:
                    pass
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=hint,
                    twofa_password=twofa_password,
                    twofa_status="matched",
                    twofa_reset_until=None
                )
            elif has_2fa is False:
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=False,
                    hint=None,
                    twofa_password=None,
                    twofa_status="no_2fa",
                    twofa_reset_until=None
                )

            # Disconnect existing client instance if any
            old_client = self._active_clients.get(account_id)
            if old_client and old_client != client:
                try:
                    await old_client.disconnect()
                except Exception:
                    pass

            # Keep active in memory
            self._active_clients[account_id] = client

            # Clean pending references
            self._pending_logins.pop(token, None)

            msg = f"Berhasil memperbarui sesi akun {display_name or phone_number}!" if is_updated else f"Berhasil menghubungkan akun {display_name or phone_number}!"
            return {
                "status": "success",
                "account_id": account_id,
                "telegram_id": me.id,
                "phone_number": phone_number,
                "display_name": display_name,
                "username": me.username,
                "is_updated": is_updated,
                "message": msg
            }
        except Exception as e:
            return {"status": "error", "message": f"Failed to save account: {str(e)}"}

    # ------------------ Account State & Actions ------------------

    async def connect_account(self, account_id: int, user_id: int) -> dict:
        """Connects a stored account from DB using its saved StringSession."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "account_deleted": True, "message": "Account not found"}

        if account_id in self._active_clients and self._active_clients[account_id].is_connected():
            return {"status": "success", "message": "Already connected", "is_active": True}

        try:
            api_id, api_hash = self._get_credentials()
            session_str = encryption_service.decrypt(account["session_string"])
            client = TelegramClient(StringSession(session_str), api_id, api_hash)
            await client.connect()

            if not await client.is_user_authorized():
                try:
                    await client.disconnect()
                except Exception:
                    pass
                self._active_clients.pop(account_id, None)
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": "Sesi akun ini telah mati/ter-revoke oleh Telegram dan telah otomatis dihapus dari daftar akun."
                }

            await self._register_active_client(account_id, client)
            await TelegramAccountModel.update_status(account_id, True)
            return {"status": "success", "message": "Account connected successfully", "is_active": True}
        except Exception as e:
            if 'client' in locals() and client:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            if is_session_dead_or_revoked(e):
                self._active_clients.pop(account_id, None)
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": f"Sesi akun mati/ter-revoke ({str(e)}) dan telah otomatis dihapus dari daftar akun."
                }
            return {"status": "error", "message": str(e)}

    async def connect_all_offline_accounts(self, user_id: int, account_ids: Optional[list[int]] = None) -> dict:
        """
        Finds all accounts that are marked offline or currently not connected in memory,
        and reconnects them all in full parallel simultaneously.
        """
        op_id = f"connect_offline_{uuid.uuid4().hex[:8]}"
        self._start_operation(op_id, "Menghubungkan Akun Offline")
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if account_ids is not None:
            target_set = set(account_ids)
            accounts = [a for a in accounts if a["id"] in target_set]

        if not accounts:
            self._finish_operation(op_id)
            return {
                "status": "success",
                "total_offline": 0,
                "connected_count": 0,
                "failed_count": 0,
                "connected_accounts": [],
                "failed_accounts": [],
                "message": "Tidak ada akun Telegram terdaftar"
            }

        # Filter accounts that are offline in DB or disconnected in memory
        offline_targets = []
        for acc in accounts:
            acc_id = acc["id"]
            client = self._active_clients.get(acc_id)
            if not acc.get("is_active") or not client or not client.is_connected():
                offline_targets.append(acc)

        if not offline_targets:
            self._finish_operation(op_id)
            return {
                "status": "success",
                "total_offline": 0,
                "connected_count": 0,
                "failed_count": 0,
                "connected_accounts": [],
                "failed_accounts": [],
                "message": "Semua akun sudah terhubung (online)"
            }

        connected_accounts = []
        failed_accounts = []
        api_id, api_hash = self._get_credentials()
        sem = asyncio.Semaphore(self.MAX_PARALLEL_WORKERS)
        release_after = len(offline_targets) > self.MAX_ACTIVE_CLIENTS

        async def _connect_single(acc):
            async with sem:
                if self._is_cancelled(op_id):
                    return
                acc_id = acc["id"]
                phone = acc.get("phone_number") or ""
                name = acc.get("display_name") or phone or f"Akun #{acc_id}"
                client = None
                try:
                    session_str = encryption_service.decrypt(acc["session_string"])
                    client = TelegramClient(StringSession(session_str), api_id, api_hash)
                    await asyncio.wait_for(client.connect(), timeout=15)

                    if await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                        me = await asyncio.wait_for(client.get_me(), timeout=10)
                        if me:
                            await TelegramAccountModel.update_status(acc_id, True)
                            new_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
                            if new_name and new_name != acc.get("display_name"):
                                await TelegramAccountModel.update_display_name(acc_id, new_name)
                            if release_after:
                                try:
                                    await client.disconnect()
                                except Exception:
                                    pass
                            else:
                                await self._register_active_client(acc_id, client)
                            connected_accounts.append({
                                "id": acc_id,
                                "name": new_name or name,
                                "phone": phone
                            })
                            return

                    # Sesi mati / tidak authorized
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    await TelegramAccountModel.update_status(acc_id, False)
                    failed_accounts.append({
                        "id": acc_id,
                        "name": name,
                        "phone": phone,
                        "error": "Sesi tidak terotorisasi / kedaluwarsa"
                    })
                except Exception as e:
                    if client:
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                    await TelegramAccountModel.update_status(acc_id, False)
                    failed_accounts.append({
                        "id": acc_id,
                        "name": name,
                        "phone": phone,
                        "error": str(e)
                    })

        try:
            await asyncio.gather(*(_connect_single(acc) for acc in offline_targets))
        finally:
            self._finish_operation(op_id)

        msg = f"Selesai: {len(connected_accounts)} akun berhasil dihubungkan"
        if failed_accounts:
            msg += f", {len(failed_accounts)} akun gagal/sesi mati"

        return {
            "status": "success",
            "total_offline": len(offline_targets),
            "connected_count": len(connected_accounts),
            "failed_count": len(failed_accounts),
            "connected_accounts": connected_accounts,
            "failed_accounts": failed_accounts,
            "message": msg
        }

    async def disconnect_account(self, account_id: int, user_id: int) -> dict:
        """Disconnects an active client without deleting from database."""
        if account_id in self._active_clients:
            client = self._active_clients.pop(account_id)
            try:
                await client.disconnect()
            except Exception:
                pass
        
        await TelegramAccountModel.update_status(account_id, False)
        return {"status": "success", "message": "Account disconnected", "is_active": False}

    async def remove_account(self, account_id: int, user_id: int) -> dict:
        """Disconnects and permanently removes account from DB."""
        if account_id in self._active_clients:
            client = self._active_clients.pop(account_id)
            try:
                # Optionally call log_out() to revoke session or just disconnect
                await client.disconnect()
            except Exception:
                pass

        deleted = await TelegramAccountModel.delete(account_id, user_id)
        if deleted:
            return {"status": "success", "message": "Account removed"}
        return {"status": "error", "message": "Account not found"}

    async def remove_accounts_bulk(self, user_id: int, account_ids: Optional[list[int]] = None) -> dict:
        """
        Disconnects local Telethon clients and removes accounts from dashboard DB ONLY.
        NEVER calls client.log_out(), so Telegram sessions remain active and safe.
        """
        user_accounts = await TelegramAccountModel.list_by_user(user_id)
        owned_ids = [acc["id"] for acc in user_accounts]

        if account_ids is None:
            ids_to_remove = owned_ids
        else:
            owned_set = set(owned_ids)
            ids_to_remove = [aid for aid in dict.fromkeys(account_ids) if aid in owned_set]

        if not ids_to_remove:
            return {
                "status": "success",
                "deleted_count": 0,
                "message": "Tidak ada akun yang cocok untuk dihapus dari daftar dashboard."
            }

        # Disconnect in-memory Telethon sockets in parallel (DO NOT call log_out)
        clients_to_disconnect = []
        for acc_id in ids_to_remove:
            client = self._active_clients.pop(acc_id, None)
            if client:
                clients_to_disconnect.append(client)

        async def _safe_disconnect(c):
            try:
                await c.disconnect()
            except Exception:
                pass

        if clients_to_disconnect:
            await asyncio.gather(*(_safe_disconnect(c) for c in clients_to_disconnect))

        deleted_count = await TelegramAccountModel.delete_many(
            user_id,
            None if account_ids is None else ids_to_remove
        )

        return {
            "status": "success",
            "deleted_count": deleted_count,
            "message": f"{deleted_count} akun berhasil dihapus dari daftar dashboard (sesi Telegram tetap aman & tidak di-logout)."
        }

    async def refresh_and_clean_accounts(self, user_id: int) -> dict:
        """
        Verifies session status for all accounts of a user.
        Updates online/offline status and profile information (display_name, username).
        DOES NOT DELETE ACCOUNTS to prevent accidental data loss.
        """
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if not accounts:
            return {
                "status": "success",
                "total_checked": 0,
                "online_count": 0,
                "offline_count": 0,
                "deleted_count": 0,
                "offline_accounts": [],
                "message": "Tidak ada akun Telegram terdaftar"
            }

        offline_accounts = []
        online_accounts = []
        sem = asyncio.Semaphore(self.MAX_PARALLEL_WORKERS)
        release_after = len(accounts) > self.MAX_ACTIVE_CLIENTS

        async def verify_account(acc):
            async with sem:
                acc_id = acc["id"]
                phone = acc.get("phone_number") or ""
                name = acc.get("display_name") or phone or f"Akun #{acc_id}"
                is_valid = False
                client = self._active_clients.get(acc_id)
                was_connected = bool(client and client.is_connected())

                try:
                    if not was_connected:
                        api_id, api_hash = self._get_credentials()
                        session_str = encryption_service.decrypt(acc["session_string"])
                        client = TelegramClient(StringSession(session_str), api_id, api_hash)
                        await asyncio.wait_for(client.connect(), timeout=15)

                    if await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                        me = await asyncio.wait_for(client.get_me(), timeout=10)
                        if me:
                            is_valid = True
                            await TelegramAccountModel.update_status(acc_id, True)
                            new_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
                            if new_name and new_name != acc.get("display_name"):
                                await TelegramAccountModel.update_display_name(acc_id, new_name)
                            if not release_after:
                                await self._register_active_client(acc_id, client)
                    else:
                        is_valid = False
                except (AuthKeyUnregisteredError, UserDeactivatedError, UserDeactivatedBanError, SessionRevokedError):
                    is_valid = False
                except Exception as e:
                    # Connection error, timeout, or temporary network glitch
                    is_valid = False
                finally:
                    if client and (not is_valid or (release_after and not was_connected)):
                        try:
                            await client.disconnect()
                        except Exception:
                            pass
                        if not is_valid:
                            self._active_clients.pop(acc_id, None)

                if not is_valid:
                    # Update status to offline in database, DO NOT DELETE
                    await TelegramAccountModel.update_status(acc_id, False)
                    offline_accounts.append({
                        "id": acc_id,
                        "name": name,
                        "phone": phone
                    })
                else:
                    online_accounts.append({
                        "id": acc_id,
                        "name": name,
                        "phone": phone
                    })

        await asyncio.gather(*(verify_account(acc) for acc in accounts))

        msg = f"Refresh selesai: {len(online_accounts)} akun online"
        if offline_accounts:
            msg += f", {len(offline_accounts)} akun offline"

        return {
            "status": "success",
            "total_checked": len(accounts),
            "online_count": len(online_accounts),
            "offline_count": len(offline_accounts),
            "deleted_count": 0,
            "offline_accounts": offline_accounts,
            "message": msg
        }

    async def clean_dead_sessions(self, user_id: int) -> dict:
        """
        Scans all accounts of a user.
        Tests whether each session is still valid or dead/revoked.
        Automatically DELETES all dead/revoked accounts from the database and memory.
        Returns detailed summary of purged accounts.
        """
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if not accounts:
            return {
                "status": "success",
                "total_scanned": 0,
                "deleted_count": 0,
                "alive_count": 0,
                "deleted_accounts": [],
                "message": "Tidak ada akun Telegram terdaftar"
            }

        deleted_accounts = []
        alive_accounts = []
        api_id, api_hash = self._get_credentials()
        sem = asyncio.Semaphore(self.MAX_PARALLEL_WORKERS)
        release_after = len(accounts) > self.MAX_ACTIVE_CLIENTS

        async def check_and_clean_single(acc):
            async with sem:
                acc_id = acc["id"]
                phone = acc.get("phone_number") or ""
                name = acc.get("display_name") or phone or f"Akun #{acc_id}"
                client = self._active_clients.get(acc_id)
                was_connected = bool(client and client.is_connected())
                is_dead = False
                dead_reason = ""

                try:
                    if not was_connected:
                        session_str = encryption_service.decrypt(acc["session_string"])
                        client = TelegramClient(StringSession(session_str), api_id, api_hash)
                        await asyncio.wait_for(client.connect(), timeout=15)

                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                        is_dead = True
                        dead_reason = "Sesi tidak terotorisasi / kedaluwarsa"
                    else:
                        me = await asyncio.wait_for(client.get_me(), timeout=10)
                        if not me:
                            is_dead = True
                            dead_reason = "GetMe gagal / kosong"
                        else:
                            await TelegramAccountModel.update_status(acc_id, True)
                            if not release_after:
                                await self._register_active_client(acc_id, client)
                            alive_accounts.append({"id": acc_id, "name": name, "phone": phone})
                except Exception as e:
                    if is_session_dead_or_revoked(e):
                        is_dead = True
                        dead_reason = str(e)
                    else:
                        # Temporary network error or timeout - do not delete, just update offline
                        await TelegramAccountModel.update_status(acc_id, False)
                finally:
                    if client and (is_dead or (release_after and not was_connected) or acc_id not in self._active_clients):
                        try:
                            await client.disconnect()
                        except Exception:
                            pass

                if is_dead:
                    self._active_clients.pop(acc_id, None)
                    await TelegramAccountModel.delete(acc_id, user_id)
                    deleted_accounts.append({
                        "id": acc_id,
                        "name": name,
                        "phone": phone,
                        "reason": dead_reason
                    })

        await asyncio.gather(*(check_and_clean_single(acc) for acc in accounts))

        return {
            "status": "success",
            "total_scanned": len(accounts),
            "deleted_count": len(deleted_accounts),
            "alive_count": len(alive_accounts),
            "deleted_accounts": deleted_accounts,
            "message": f"Pembersihan selesai! {len(deleted_accounts)} akun mati/ter-revoke berhasil dihapus dari dashboard. {len(alive_accounts)} akun aktif tersisa."
        }

    # ------------------ Active Devices / Authorizations ------------------

    async def get_account_authorizations(self, account_id: int, user_id: int) -> dict:
        """Queries Telegram for all active authorizations (devices / sessions) of an account."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            auths_res = await client(GetAuthorizationsRequest())
            authorizations = []
            for a in auths_res.authorizations:
                date_created_str = a.date_created.strftime("%Y-%m-%d %H:%M:%S") if getattr(a, 'date_created', None) else "-"
                date_active_str = a.date_active.strftime("%Y-%m-%d %H:%M:%S") if getattr(a, 'date_active', None) else "-"
                
                authorizations.append({
                    "hash": str(a.hash),
                    "device_model": a.device_model or "Tidak diketahui",
                    "platform": a.platform or "-",
                    "system_version": a.system_version or "-",
                    "app_name": a.app_name or "Telegram App",
                    "app_version": a.app_version or "-",
                    "date_created": date_created_str,
                    "date_active": date_active_str,
                    "ip": a.ip or "-",
                    "country": a.country or "-",
                    "region": a.region or "",
                    "current": bool(getattr(a, 'current', False)),
                    "official_app": bool(getattr(a, 'official_app', False)),
                    "password_pending": bool(getattr(a, 'password_pending', False))
                })

            # Sort: current session first, then active date descending
            authorizations.sort(key=lambda x: (not x["current"], x["date_active"] == "-"))

            return {
                "status": "success",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "total_devices": len(authorizations),
                "authorizations": authorizations
            }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            await TelegramAccountModel.update_status(account_id, False)
            return {"status": "error", "message": "Akun Telegram telah dinonaktifkan / di-banned"}
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal mengambil daftar perangkat: {str(e)}"}

    async def terminate_account_authorization(self, account_id: int, user_id: int, auth_hash: int) -> dict:
        """Terminates a specific authorization/device of an account."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi"}

            await client(ResetAuthorizationRequest(hash=int(auth_hash)))
            return {
                "status": "success",
                "message": "Sesi perangkat berhasil diputuskan dari Telegram."
            }
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal memutuskan sesi perangkat: {str(e)}"}

    async def terminate_all_other_authorizations(self, account_id: int, user_id: int) -> dict:
        """Terminates all other authorizations/sessions of an account except the current bot session."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            from telethon.tl.functions.auth import ResetAuthorizationsRequest
            await client(ResetAuthorizationsRequest())
            return {
                "status": "success",
                "message": "Seluruh sesi perangkat lain berhasil diputuskan! Hanya sesi bot ini yang tersisa."
            }
        except FreshResetAuthorisationForbiddenError:
            return {
                "status": "error",
                "message": "Telegram menolak karena sesi bot ini masih baru (< 24 jam). Telegram mewajibkan waktu tunggu 24 jam sebelum diizinkan mematikan sesi lain. Silakan coba lagi setelah 24 jam atau lakukan terminate dari aplikasi HP Anda."
            }
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal memutuskan sesi lain: {str(e)}"}

    async def terminate_other_devices_bulk(self, user_id: int, account_ids: list[int]) -> list[dict]:
        """Performs bulk termination of other authorizations across multiple accounts in parallel."""
        unique_ids = list(dict.fromkeys(account_ids or []))
        if not unique_ids:
            return []
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        acc_map = {acc["id"]: acc for acc in all_accounts}

        async def _worker(idx: int, acc_id: int, op_id: str) -> dict:
            acc = acc_map.get(acc_id, {})
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            res = await self.terminate_all_other_authorizations(acc_id, user_id)
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res.get("status"),
                "message": res.get("message")
            }

        def _cancel_row(idx: int, acc_id: int) -> dict:
            acc = acc_map.get(acc_id, {})
            return {
                "account_id": acc_id,
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dibatalkan"
            }

        return await self._run_parallel_bulk(
            "term_other",
            "Putuskan Sesi Lain Massal",
            unique_ids,
            _worker,
            delay_seconds=0.0,
            cancel_row_fn=_cancel_row,
        )

    async def logout_account(self, account_id: int, user_id: int, delete_from_db: bool = False) -> dict:
        """
        Officially logs out from Telegram, permanently revoking the session AuthKey on Telegram servers.
        Optionally deletes the record from database or marks it offline.
        """
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                if delete_from_db:
                    await TelegramAccountModel.delete(account_id, user_id)
                else:
                    await TelegramAccountModel.update_status(account_id, False)
                return {
                    "status": "success",
                    "message": "Sesi akun sudah mati/tidak aktif dan telah dibersihkan."
                }
            client = self._active_clients.get(account_id)

        try:
            await client.log_out()
        except Exception:
            try:
                await client.disconnect()
            except Exception:
                pass
        finally:
            self._active_clients.pop(account_id, None)

        if delete_from_db:
            await TelegramAccountModel.delete(account_id, user_id)
        else:
            await TelegramAccountModel.update_status(account_id, False)

        return {
            "status": "success",
            "message": "Sesi akun berhasil di-logout secara permanen dari server Telegram. AuthKey sesi telah mati total."
        }

    async def logout_bulk_accounts(self, user_id: int, account_ids: list[int], delete_from_db: bool = False) -> list[dict]:
        """Performs bulk logout across multiple accounts in parallel."""
        unique_ids = list(dict.fromkeys(account_ids or []))
        if not unique_ids:
            return []
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        acc_map = {acc["id"]: acc for acc in all_accounts}

        async def _worker(idx: int, acc_id: int, op_id: str) -> dict:
            acc = acc_map.get(acc_id, {})
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            res = await self.logout_account(acc_id, user_id, delete_from_db=delete_from_db)
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res.get("status"),
                "message": res.get("message")
            }

        def _cancel_row(idx: int, acc_id: int) -> dict:
            acc = acc_map.get(acc_id, {})
            return {
                "account_id": acc_id,
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dibatalkan"
            }

        return await self._run_parallel_bulk(
            "logout",
            "Logout Massal Akun",
            unique_ids,
            _worker,
            delay_seconds=0.0,
            cancel_row_fn=_cancel_row,
        )

    # ------------------ Group Join Methods ------------------

    def _parse_group_target(self, group_input: str) -> dict:
        """Parses group input link or username into structured target format."""
        clean = group_input.strip()
        if "?" in clean:
            clean = clean.split("?")[0]
        clean = clean.rstrip("/")

        # Private invite link with '+' or 'joinchat/'
        if "/+" in clean or clean.startswith("+"):
            hash_part = clean.split("+")[-1].strip()
            return {"type": "private", "hash": hash_part}
        elif "joinchat/" in clean:
            hash_part = clean.split("joinchat/")[-1].strip()
            return {"type": "private", "hash": hash_part}
        else:
            # Public username
            username = clean
            for prefix in ["https://t.me/", "http://t.me/", "t.me/", "@"]:
                if username.startswith(prefix):
                    username = username[len(prefix):]
            username = username.strip().split("/")[0]
            return {"type": "public", "username": username}

    async def join_group_single(self, client: TelegramClient, target: dict) -> dict:
        """Executes group join on a single active TelegramClient."""
        try:
            if target["type"] == "private":
                await client(ImportChatInviteRequest(target["hash"]))
                return {"status": "success", "message": "Berhasil bergabung ke grup privat"}
            else:
                entity = await client.get_entity(target["username"])
                await client(JoinChannelRequest(entity))
                return {"status": "success", "message": f"Berhasil bergabung ke @{target['username']}"}
        except UserAlreadyParticipantError:
            return {"status": "already_joined", "message": "Sudah menjadi anggota grup ini"}
        except (InviteHashExpiredError, InviteHashInvalidError):
            return {"status": "error", "message": "Link undangan privat kedaluwarsa atau tidak valid"}
        except (UsernameInvalidError, UsernameNotOccupiedError):
            return {"status": "error", "message": "Username grup/channel tidak ditemukan"}
        except ChannelPrivateError:
            return {"status": "error", "message": "Grup bersifat privat atau akun dibatasi/di-ban"}
        except FloodWaitError as e:
            return {"status": "flood_wait", "seconds": e.seconds, "message": f"Terkena limit Telegram, tunggu {e.seconds}s"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def join_group_bulk(
        self,
        user_id: int,
        group_link: str,
        account_ids: Optional[list[int]] = None,
        delay_seconds: int = 0
    ) -> list[dict]:
        """Runs group join across all target accounts in full parallel (with optional stagger delay)."""
        target = self._parse_group_target(group_link)
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang tersedia"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "status": "error",
                        "message": f"Gagal menghubungkan akun: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            res = await self.join_group_single(client, target)
            return {
                "account_id": acc_id,
                "name": acc_name,
                "status": res["status"],
                "message": res["message"]
            }

        return await self._run_parallel_bulk(
            "join_group",
            f"Join Grup: {group_link}",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_seconds)),
        )

    # ------------------ Mass Group Messaging (Chat Grup) ------------------

    async def send_group_message_single(
        self,
        client: TelegramClient,
        target: dict,
        message_text: str,
        auto_join: bool = True
    ) -> dict:
        """Sends a message to target group/channel from a single active TelegramClient."""
        try:
            entity = None
            if target["type"] == "private":
                try:
                    invite = await client(CheckChatInviteRequest(target["hash"]))
                    if isinstance(invite, ChatInviteAlready):
                        entity = invite.chat
                    elif auto_join:
                        joined = await client(ImportChatInviteRequest(target["hash"]))
                        if hasattr(joined, 'chats') and joined.chats:
                            entity = joined.chats[0]
                        else:
                            invite_after = await client(CheckChatInviteRequest(target["hash"]))
                            if isinstance(invite_after, ChatInviteAlready):
                                entity = invite_after.chat
                    else:
                        return {"status": "not_joined", "message": "Akun belum bergabung ke grup privat ini"}
                except UserAlreadyParticipantError:
                    pass
                except (InviteHashExpiredError, InviteHashInvalidError):
                    return {"status": "error", "message": "Link undangan privat kedaluwarsa atau tidak valid"}
                except Exception as e:
                    return {"status": "error", "message": f"Gagal memproses grup privat: {str(e)}"}
            else:
                try:
                    entity = await client.get_entity(target["username"])
                    if auto_join:
                        try:
                            await client(JoinChannelRequest(entity))
                        except UserAlreadyParticipantError:
                            pass
                        except Exception:
                            pass
                except (UsernameInvalidError, UsernameNotOccupiedError):
                    return {"status": "error", "message": "Username grup tidak ditemukan"}
                except Exception as e:
                    return {"status": "error", "message": f"Gagal menemukan grup: {str(e)}"}

            if not entity:
                return {"status": "error", "message": "Target grup tidak dapat diakses"}

            # Send the message
            sent_msg = await client.send_message(entity, message_text)
            return {
                "status": "success",
                "message_id": getattr(sent_msg, 'id', None),
                "message": "Pesan berhasil terkirim"
            }
        except ChatWriteForbiddenError:
            return {"status": "forbidden", "message": "Grup membatasi izin chat untuk anggota / hanya admin yang bisa kirim pesan"}
        except UserBannedInChannelError:
            return {"status": "banned", "message": "Akun dibatasi atau di-banned di grup ini"}
        except ChannelPrivateError:
            return {"status": "error", "message": "Grup bersifat privat atau akun tidak memiliki akses"}
        except SlowModeWaitError as e:
            return {"status": "slowmode", "message": f"Grup mengaktifkan slowmode, perlu tunggu {e.seconds} detik"}
        except FloodWaitError as e:
            return {"status": "flood_wait", "seconds": e.seconds, "message": f"Limit Telegram (FloodWait {e.seconds}s)"}
        except Exception as e:
            return {"status": "error", "message": f"Gagal kirim pesan: {str(e)}"}

    async def send_group_message_bulk(
        self,
        user_id: int,
        group_link: str,
        messages: list[str],
        distribution_mode: str = "random",
        auto_join: bool = True,
        account_ids: Optional[list[int]] = None,
        delay_seconds: int = 0
    ) -> list[dict]:
        """Sends distributed message variations across all target accounts in full parallel."""
        target = self._parse_group_target(group_link)
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang tersedia"}]

        clean_messages = [m.strip() for m in messages if m and m.strip()]
        if not clean_messages:
            clean_messages = ["Halo semua, salam kenal!"]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            selected_text = (
                clean_messages[idx % len(clean_messages)]
                if distribution_mode == "round_robin"
                else random.choice(clean_messages)
            )

            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "phone": acc.get("phone_number"),
                        "text": selected_text,
                        "status": "error",
                        "message": f"Gagal menghubungkan akun: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            res = await self.send_group_message_single(client, target, selected_text, auto_join)
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "text": selected_text,
                "status": res["status"],
                "message": res["message"]
            }

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "text": "",
                "status": "cancelled",
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "send_msg",
            f"Kirim Pesan Grup: {group_link}",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_seconds)),
            cancel_row_fn=_cancel_row,
        )

    # ------------------ Health & SpamBot Checker ------------------

    _SPAMBOT_FROZEN_KEYWORDS = (
        "blocked for violations",
        "account was blocked",
        "account has been blocked",
        "telegram terms of service",
        "telegram.org/tos",
        "account is frozen",
        "account has been frozen",
        "has been frozen",
        "frozen account",
        "read-only mode",
        "read-only",
        "scheduled for deletion",
        "akun anda diblokir",
        "diblokir karena melanggar",
        "diblokir karena pelanggaran",
        "ketentuan layanan telegram",
        "akun anda dibekukan",
        "telah dibekukan",
        "dibekukan",
        "mode hanya-baca",
        "mode hanya baca",
        "аккаунт был заблокирован",
        "заблокирован за нарушение",
        "условий использования telegram",
        "аккаунт заморожен",
        "был заморожен",
        "заморожен",
        "режим только для чтения",
        "cuenta fue bloqueada",
        "cuenta ha sido bloqueada",
        "bloqueada por infringir",
        "términos de servicio de telegram",
        "cuenta está congelada",
        "congelada",
        "conta foi bloqueada",
        "bloqueada por violações",
        "termos de serviço do telegram",
        "conta está congelada",
        "تم حظر حسابك",
        "انتهاك شروط",
        "شروط خدمة تيليجرام",
        "تم تجميد حسابك",
        "حسابك مجمد",
        "hesabınız engellendi",
        "telegram hizmet şartları",
        "hesabınız donduruldu",
        "donduruldu",
        "compte a été bloqué",
        "conditions d'utilisation de telegram",
        "compte est gelé",
        "konto wurde wegen verstößen",
        "konto wurde gesperrt",
        "nutzungsbedingungen von telegram",
        "eingefroren",
        "违反",
        "服务条款",
        "已被冻结",
        "账号已冻结",
        "帐户已冻结",
        "tài khoản của bạn đã bị khóa",
        "điều khoản dịch vụ",
        "bị đóng băng",
        "обліковий запис заблоковано",
        "умов використання telegram",
        "заморожено",
    )

    _SPAMBOT_CLEAN_KEYWORDS = (
        "good news",
        "no limits are currently applied",
        "no limits",
        "free as a bird",
        "kabar baik",
        "akun anda tidak dibatasi",
        "tidak dibatasi",
        "tidak ada batasan",
        "sebebas burung",
        "bebas dari batasan",
        "хорошие новости",
        "свободен от каких-либо ограничений",
        "свободны, как птица",
        "нет ограничений",
        "никаких ограничений",
        "buenas noticias",
        "no hay límites",
        "sin límites",
        "no se aplican límites",
        "libre como un pájaro",
        "boas notícias",
        "não há limites",
        "sem limites",
        "livre como um pássaro",
        "bonne nouvelle",
        "aucune limite",
        "pas de limites",
        "libre comme l'air",
        "libre comme un oiseau",
        "gute nachrichten",
        "keine einschränkungen",
        "frei wie ein vogel",
        "buone notizie",
        "nessuna limitazione",
        "nessun limite",
        "libero come un uccello",
        "iyi haber",
        "hiçbir kısıtlama",
        "kısıtlama yok",
        "kuş kadar özgür",
        "أخبار سارة",
        "لا توجد قيود",
        "لا يوجد قيود",
        "حر كالطير",
        "خبر خوب",
        "محدودیتی اعمال نشده",
        "بدون محدودیت",
        "好消息",
        "没有任何限制",
        "没有限制",
        "tin tốt",
        "không có giới hạn",
        "không bị giới hạn",
        "tự do như chim",
        "гарні новини",
        "жодних обмежень",
        "немає обмежень",
        "вільний як птах",
        "goed nieuws",
        "geen beperkingen",
        "vrij als een vogel",
        "dobre wieści",
        "brak ograniczeń",
        "wolny jak ptak",
        "berita baik",
        "tiada had",
        "tidak dihadkan",
    )

    _SPAMBOT_TEMP_KEYWORDS = (
        "limited until",
        "automatically released",
        "automatically lifted",
        "will be lifted on",
        "temporarily limited",
        "temporary limit",
        "temporarily",
        "reduced times for initial limitations",
        "dibatasi hingga",
        "dibatasi sampai",
        "dilepaskan secara otomatis",
        "dilepas secara otomatis",
        "dicabut secara otomatis",
        "dibatasi sementara",
        "batasan sementara",
        "sementara waktu",
        "ограничен до",
        "ограничения будут автоматически сняты",
        "автоматически сняты",
        "временные ограничения",
        "временно ограничен",
        "limitada hasta",
        "se liberará automáticamente",
        "liberada automáticamente",
        "temporalmente",
        "limitada até",
        "liberada automaticamente",
        "temporariamente",
        "limité jusqu'au",
        "limité jusqu",
        "automatiquement levée",
        "temporairement",
        "eingeschränkt bis",
        "automatisch aufgehoben",
        "vorübergehend",
        "tarihine kadar kısıtlandı",
        "otomatik olarak kaldırılacak",
        "geçici olarak",
        "مقيد حتى",
        "رفع القيود تلقائيا",
        "رفع القيود تلقائيًا",
        "مؤقتا",
        "مؤقتًا",
        "限制至",
        "自动解除",
        "暂时",
        "bị giới hạn cho đến",
        "giới hạn cho đến",
        "tự động gỡ bỏ",
        "tạm thời",
        "обмежено до",
        "автоматично знято",
        "тимчасово",
    )

    _SPAMBOT_CONTENT_KEYWORDS = (
        "abuse@telegram.org",
        "public content you posted",
        "illegal public content",
        "create new channels or post messages in other public places",
        "konten publik",
        "konten ilegal",
        "membuat channel baru atau mengirim pesan di tempat publik",
        "незаконный контент",
        "публичный контент",
        "создавать новые каналы",
        "contenido público",
        "contenido ilegal",
        "crear nuevos canales",
    )

    _SPAMBOT_GEO_KEYWORDS = (
        "some phone numbers may trigger",
        "phone numbers may trigger",
        "get less strict limits",
        "beberapa nomor telepon dapat memicu",
        "nomor telepon dapat memicu",
        "batasan yang lebih longgar",
        "некоторые номера телефонов могут вызывать",
        "менее строгие ограничения",
        "algunos números de teléfono pueden",
        "límites menos estrictos",
        "alguns números de telefone podem",
        "limites menos rigorosos",
        "بعض أرقام الهواتف",
        "قيود أقل صرامة",
        "bazı telefon numaraları",
        "daha az katı kısıtlamalar",
    )

    _SPAMBOT_PERM_KEYWORDS = (
        "harsh response",
        "limited by mistake",
        "i'm very sorry that you had to contact me",
        "some actions can trigger",
        "permanently limited",
        "respon kasar",
        "respons kasar",
        "respons keras",
        "respon keras",
        "saya meminta maaf sedalam-dalamnya",
        "dibatasi karena kesalahaan",
        "dibatasi karena kesalahan",
        "dibatasi secara tidak sengaja",
        "beberapa tindakan dapat memicu",
        "limit permanen",
        "permanen",
        "dura respuesta",
        "respuesta severa",
        "siento mucho que hayas tenido que contactarme",
        "limitada por error",
        "algunas acciones pueden generar",
        "permanente",
        "жесткую реакцию",
        "жёсткую реакцию",
        "очень жаль, что вам пришлось обратиться",
        "некоторые действия могут вызывать",
        "ограничен по ошибке",
        "навсегда",
        "resposta severa",
        "sinto muito que você tenha tido que entrar em contato",
        "limitada por engano",
        "algumas ações podem",
        "réponse sévère",
        "désolé que vous ayez dû me contacter",
        "limité par erreur",
        "harte reaktion",
        "tut mir sehr leid, dass sie mich kontaktieren mussten",
        "versehentlich eingeschränkt",
        "sert bir tepki",
        "benimle iletişime geçmek zorunda kaldığınız için",
        "yanlışlıkla kısıtlandığını",
        "استجابة قاسية",
        "رد فعل قاس",
        "آسف جدًا",
        "عن طريق الخطأ",
        "بشكل دائم",
        "严厉的回应",
        "很抱歉您不得不联系我",
        "误判",
        "永久",
        "phản ứng gay gắt",
        "rất tiếc vì bạn phải liên hệ",
        "bị giới hạn do nhầm lẫn",
        "vĩnh viễn",
        "жорстку реакцію",
        "дуже шкода, що вам довелося звернутися",
        "обмежено помилково",
    )

    _SPAMBOT_TEMP_DATE_RE = re.compile(
        r"\b(?:until|hingga|sampai|hasta|jusqu'au|bis)\s+\d{1,2}\s+[a-zа-яё]+\s+\d{4}",
        re.IGNORECASE,
    )

    @classmethod
    def classify_spambot_response(cls, resp_text: Optional[str]) -> tuple[str, str, str]:
        """Classifies a raw @SpamBot message across languages into (status, badge, message)."""
        raw = (resp_text or "").strip()
        if not raw:
            return ("unknown", "Tidak Diketahui", "Respon @SpamBot kosong.")

        normalized = (
            raw.lower()
            .replace("\u2019", "'")
            .replace("\u2018", "'")
            .replace("`", "'")
            .replace("\u00b4", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
        )
        normalized = re.sub(r"\s+", " ", normalized)

        if any(k in normalized for k in cls._SPAMBOT_FROZEN_KEYWORDS):
            return ("frozen", "❄️ Frozen Account", raw)
        if any(k in normalized for k in cls._SPAMBOT_CLEAN_KEYWORDS):
            return ("clean", "🟢 Clean / Normal", raw)
        if any(k in normalized for k in cls._SPAMBOT_TEMP_KEYWORDS) or cls._SPAMBOT_TEMP_DATE_RE.search(normalized):
            return ("temp_limited", "🟡 Limit Sementara", raw)
        if any(k in normalized for k in cls._SPAMBOT_CONTENT_KEYWORDS):
            return ("content_limited", "🟣 Limit Konten Publik", raw)
        if any(k in normalized for k in cls._SPAMBOT_GEO_KEYWORDS):
            return ("geo_limited", "🟠 Limit Nomor / Geo", raw)
        if any(k in normalized for k in cls._SPAMBOT_PERM_KEYWORDS):
            return ("perm_limited", "🔴 Limit Permanen", raw)
        return ("limited", "🟡 Limited Lainnya", raw)

    async def check_account_health(self, account_id: int, user_id: int) -> dict:
        """Queries official @SpamBot to verify account limitations and health."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "badge": "Error", "message": "Akun tidak ditemukan"}

        # Ensure client is connected
        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "banned",
                    "badge": "Banned / Mati",
                    "account_deleted": connect_res.get("account_deleted", False),
                    "message": connect_res.get("message", "Sesi mati / kedaluwarsa")
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "banned",
                    "badge": "Banned / Mati",
                    "account_deleted": True,
                    "message": "Sesi tidak terotorisasi (mati/revoke) dan telah otomatis dihapus dari daftar akun."
                }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            cl = self._active_clients.pop(account_id, None)
            if cl and cl.is_connected():
                try:
                    await cl.disconnect()
                except Exception:
                    pass
            await TelegramAccountModel.delete(account_id, user_id)
            return {
                "status": "banned",
                "badge": "Banned / Mati",
                "account_deleted": True,
                "message": "Akun Telegram telah mati/ter-revoke dan telah otomatis dihapus dari daftar akun."
            }
        except Exception as e:
            if is_account_frozen_error(e):
                msg = f"❄️ Akun Frozen / Dibekukan oleh Telegram ({str(e)})"
                await TelegramAccountModel.update_spambot_status(account_id, "frozen", msg)
                return {
                    "status": "frozen",
                    "badge": "❄️ Frozen Account",
                    "message": msg
                }
            if is_session_dead_or_revoked(e):
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "banned",
                    "badge": "Banned / Mati",
                    "account_deleted": True,
                    "message": f"Sesi akun mati/ter-revoke ({str(e)}) dan telah otomatis dihapus dari daftar akun."
                }
            return {"status": "banned", "badge": "Banned / Mati", "message": f"Error otorisasi: {str(e)}"}

        # Conversation with @SpamBot
        try:
            async with client.conversation("@SpamBot", timeout=12) as conv:
                await conv.send_message("/start")
                response = await conv.get_response()
                resp_text = (response.text or response.raw_text or "").strip()

                status, badge, message = self.classify_spambot_response(resp_text)
                if status != "unknown":
                    await TelegramAccountModel.update_spambot_status(account_id, status, message)
                return {
                    "status": status,
                    "badge": badge,
                    "message": message
                }
        except PeerFloodError:
            msg = "PeerFloodError: Akun dibatasi untuk mengirim pesan baru."
            await TelegramAccountModel.update_spambot_status(account_id, "limited", msg)
            return {
                "status": "limited",
                "badge": "🟡 Limited Lainnya",
                "message": msg
            }
        except FloodWaitError as e:
            return {
                "status": "flood_wait",
                "badge": "Flood Wait",
                "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."
            }
        except asyncio.TimeoutError:
            return {
                "status": "unknown",
                "badge": "Tidak Merespon",
                "message": "@SpamBot tidak merespon dalam 12 detik."
            }
        except Exception as e:
            if is_account_frozen_error(e):
                msg = f"❄️ Akun Frozen / Dibekukan oleh Telegram ({str(e)})"
                await TelegramAccountModel.update_spambot_status(account_id, "frozen", msg)
                return {
                    "status": "frozen",
                    "badge": "❄️ Frozen Account",
                    "message": msg
                }
            return {
                "status": "unknown",
                "badge": "Error",
                "message": str(e)
            }

    async def check_all_accounts_health(self, user_id: int, account_ids: Optional[list[int]] = None) -> list[dict]:
        """Runs @SpamBot health checks on all or filtered accounts in full parallel."""
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if account_ids is not None:
            target_set = set(account_ids)
            accounts = [a for a in accounts if a["id"] in target_set]
        if not accounts:
            return []

        count_desc = f"{len(accounts)} Akun Terfilter" if account_ids is not None else f"Semua Akun ({len(accounts)})"
        release_after = len(accounts) > self.MAX_ACTIVE_CLIENTS

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            was_connected = bool(self._active_clients.get(acc_id) and self._active_clients[acc_id].is_connected())
            try:
                health = await self.check_account_health(acc_id, user_id)
                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "phone": acc.get("phone_number"),
                    "status": health["status"],
                    "badge": health.get("badge", health["status"]),
                    "message": health["message"]
                }
            finally:
                if release_after:
                    await self._release_transient_client(acc_id, was_connected)

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "badge": "Dibatalkan",
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "health",
            f"Cek Status @SpamBot ({count_desc})",
            accounts,
            _worker,
            delay_seconds=0.0,
            cancel_row_fn=_cancel_row,
        )

    # ------------------ Telegram Login OTP Retrieval ------------------

    @staticmethod
    def _extract_otp_from_text(text: str) -> Optional[str]:
        """Extracts 5 or 6 digit login code from Telegram Service Notification text."""
        if not text:
            return None
        # Priority 1: explicitly labeled code (Indonesian, English, Russian, Spanish, etc.)
        m = re.search(r'(?:kode masuk|kode login|login code|confirmation code|verification code|código de inicio de sesión|код подтверждения)[^0-9]*([0-9]{5,6})', text, re.IGNORECASE)
        if m:
            return m.group(1)
        # Priority 2: 5 consecutive digits
        m5 = re.search(r'(?<!\d)(\d{5})(?!\d)', text)
        if m5:
            return m5.group(1)
        # Priority 3: 6 consecutive digits
        m6 = re.search(r'(?<!\d)(\d{6})(?!\d)', text)
        if m6:
            return m6.group(1)
        return None

    async def get_account_otp(self, account_id: int, user_id: int, limit: int = 5) -> dict:
        """Fetches the latest OTP login code and messages from Telegram Service Notifications (777000)."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        # Ensure client is connected
        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return connect_res
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": "Sesi tidak terotorisasi (mati/revoke) dan telah otomatis dihapus dari daftar akun"
                }

            # Fetch messages from official Telegram Notifications peer (777000)
            messages = await client.get_messages(777000, limit=limit)
            
            parsed_messages = []
            latest_otp = None
            latest_otp_time = None
            latest_otp_message = None

            for msg in messages:
                text = msg.text or ""
                code = self._extract_otp_from_text(text)
                date_iso = msg.date.isoformat() if msg.date else None
                
                parsed_messages.append({
                    "id": msg.id,
                    "date": date_iso,
                    "text": text,
                    "otp_code": code
                })

                if not latest_otp and code:
                    latest_otp = code
                    latest_otp_time = date_iso
                    latest_otp_message = text

            # Check 2FA status if not already checked or if requested
            raw_has_2fa = account.get("has_2fa")
            bool_has_2fa = bool(raw_has_2fa) if raw_has_2fa is not None else None
            twofa_info = {
                "has_2fa": bool_has_2fa,
                "twofa_password": account.get("twofa_password"),
                "twofa_status": account.get("twofa_status"),
                "twofa_reset_until": account.get("twofa_reset_until"),
                "twofa_hint": account.get("twofa_hint")
            }

            # If 2FA status is unknown in DB, run a check automatically
            if account.get("has_2fa") is None:
                try:
                    check_2fa_res = await self.check_account_2fa(account_id, user_id)
                    if check_2fa_res.get("status") == "success":
                        twofa_info = {
                            "has_2fa": check_2fa_res.get("has_2fa"),
                            "twofa_password": check_2fa_res.get("twofa_password"),
                            "twofa_status": check_2fa_res.get("twofa_status"),
                            "twofa_reset_until": check_2fa_res.get("twofa_reset_until"),
                            "twofa_hint": check_2fa_res.get("hint")
                        }
                except Exception:
                    pass

            return {
                "status": "success",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "latest_otp": latest_otp,
                "latest_otp_time": latest_otp_time,
                "latest_otp_message": latest_otp_message,
                "twofa": twofa_info,
                "messages": parsed_messages,
                "count": len(parsed_messages)
            }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            cl = self._active_clients.pop(account_id, None)
            if cl and cl.is_connected():
                try:
                    await cl.disconnect()
                except Exception:
                    pass
            await TelegramAccountModel.delete(account_id, user_id)
            return {
                "status": "error",
                "session_revoked": True,
                "account_deleted": True,
                "account_id": account_id,
                "message": "Akun Telegram telah mati/ter-revoke dan telah otomatis dihapus dari daftar akun."
            }
        except Exception as e:
            if is_session_dead_or_revoked(e):
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": f"Sesi akun mati/ter-revoke ({str(e)}) dan telah otomatis dihapus dari daftar akun."
                }
            return {"status": "error", "message": f"Gagal mengambil pesan OTP: {str(e)}"}

    # ------------------ 2FA & Email Status Checker ------------------

    @staticmethod
    def _extract_email_info(pwd, pwd_settings=None) -> tuple[bool, Optional[str], str, str]:
        """Extracts email presence, address/pattern, status code, and summary message from Telegram Password objects."""
        login_email = (getattr(pwd, "login_email_pattern", None) or "").strip()
        unconfirmed_email = (getattr(pwd, "email_unconfirmed_pattern", None) or "").strip()
        has_recovery = bool(getattr(pwd, "has_recovery", False))
        recovery_email = (getattr(pwd_settings, "email", None) or "").strip() if pwd_settings else ""

        parts = []
        if login_email:
            parts.append(("Login", login_email))
        if recovery_email:
            parts.append(("2FA", recovery_email))

        if parts or has_recovery:
            if len(parts) == 1:
                display_email = parts[0][1]
            elif len(parts) >= 2:
                if parts[0][1].lower() == parts[1][1].lower():
                    display_email = parts[0][1]
                else:
                    display_email = f"{parts[0][0]}: {parts[0][1]} | {parts[1][0]}: {parts[1][1]}"
            else:
                display_email = "Recovery 2FA (Aktif)"
            return True, display_email, "has_email", f"Email Terpasang: {display_email}"

        if unconfirmed_email:
            return True, unconfirmed_email, "unconfirmed", f"Email Belum Konfirmasi: {unconfirmed_email}"

        return False, None, "no_email", "Tidak ada email / surel terpasang"

    @staticmethod
    def _parse_2fa_passwords(raw: Optional[str] = None, extra_list: Optional[list[str]] = None) -> list[str]:
        """Parses one or many 2FA passwords from list and/or comma/newline-separated string, preserving order."""
        parsed: list[str] = []
        if extra_list:
            for item in extra_list:
                if item is None:
                    continue
                for part in re.split(r"[\r\n,]+", str(item)):
                    val = part.strip()
                    if val and val not in parsed:
                        parsed.append(val)
        if raw:
            for part in re.split(r"[\r\n,]+", str(raw)):
                val = part.strip()
                if val and val not in parsed:
                    parsed.append(val)
        return parsed

    async def check_account_2fa(
        self,
        account_id: int,
        user_id: int,
        custom_password: Optional[str] = None,
        custom_passwords: Optional[list[str]] = None,
        include_defaults: bool = True,
    ) -> dict:
        """Queries Telegram to check if Two-Step Verification (2FA) is enabled, verifies saved/known passwords, and retrieves hint."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            pwd = await client(GetPasswordRequest())
            has_2fa = bool(pwd.has_password)
            hint = getattr(pwd, 'hint', None)
            has_recovery = getattr(pwd, 'has_recovery', False)
            pending_reset_date = getattr(pwd, 'pending_reset_date', None)

            if not has_2fa:
                has_email, email_address, email_status, _ = self._extract_email_info(pwd, None)
                try:
                    await TelegramAccountModel.update_email_status(
                        account_id=account_id,
                        has_email=has_email,
                        email_address=email_address,
                        email_status=email_status
                    )
                except Exception:
                    pass
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=False,
                    hint=hint,
                    twofa_password=None,
                    twofa_status="no_2fa",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": False,
                    "twofa_password": None,
                    "twofa_status": "no_2fa",
                    "twofa_reset_until": None,
                    "hint": hint,
                    "has_email": has_email,
                    "email_address": email_address,
                    "email_status": email_status,
                    "message": "2FA Tidak Aktif (Tanpa Password)"
                }

            # Build candidate passwords:
            # 1. Explicit custom password(s) (if provided)
            # 2. If include_defaults (or no custom passwords): saved DB password, defaults (0707/26/7/466), and user's known passwords
            custom_list = self._parse_2fa_passwords(custom_password, custom_passwords)
            candidates = list(custom_list)

            if include_defaults or not candidates:
                saved_pwd = account.get("twofa_password")
                if saved_pwd and str(saved_pwd) not in candidates:
                    candidates.append(str(saved_pwd))

                for default_cand in ["0707", "26", "7", "466"]:
                    if default_cand not in candidates:
                        candidates.append(default_cand)

                try:
                    user_known_pwds = await TelegramAccountModel.get_distinct_2fa_passwords(user_id)
                    cap = max(12, len(custom_list) + 6)
                    for kp in user_known_pwds:
                        if kp not in candidates and len(candidates) < cap:
                            candidates.append(kp)
                except Exception:
                    pass

            matched_pwd = None
            matched_settings = None
            for cand in candidates:
                try:
                    # Ambil SRP challenge baru setiap percobaan karena Telegram meng-invalidasi srp_id setelah percobaan password yang salah
                    pwd_cand = await client(GetPasswordRequest())
                    check_srp = pwd_mod.compute_check(pwd_cand, cand)
                    matched_settings = await client(GetPasswordSettingsRequest(password=check_srp))
                    matched_pwd = cand
                    break
                except PasswordHashInvalidError:
                    continue
                except Exception:
                    continue

            has_email, email_address, email_status, _ = self._extract_email_info(pwd, matched_settings)
            try:
                await TelegramAccountModel.update_email_status(
                    account_id=account_id,
                    has_email=has_email,
                    email_address=email_address,
                    email_status=email_status
                )
            except Exception:
                pass

            if matched_pwd:
                # Jika akun sebelumnya memiliki pending reset tapi ternyata password cocok,
                # batalkan pending reset tersebut agar akun kembali normal
                if pending_reset_date:
                    try:
                        await client(DeclinePasswordResetRequest())
                    except Exception:
                        pass

                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=hint,
                    twofa_password=matched_pwd,
                    twofa_status="matched",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": True,
                    "twofa_password": matched_pwd,
                    "twofa_status": "matched",
                    "twofa_reset_until": None,
                    "hint": hint,
                    "has_email": has_email,
                    "email_address": email_address,
                    "email_status": email_status,
                    "message": f"2FA Aktif - Sandi 2FA: '{matched_pwd}'"
                }

            # None of the candidate passwords matched.
            # JANGAN LANGSUNG RESET! Cek apakah sudah ada pending_reset_date dari Telegram sebelumnya
            if pending_reset_date:
                reset_until_str = pending_reset_date.strftime("%Y-%m-%d %H:%M:%S")
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=hint,
                    twofa_password=None,
                    twofa_status="reset_pending",
                    twofa_reset_until=reset_until_str
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": True,
                    "twofa_password": None,
                    "twofa_status": "reset_pending",
                    "twofa_reset_until": reset_until_str,
                    "hint": hint,
                    "has_email": has_email,
                    "email_address": email_address,
                    "email_status": email_status,
                    "message": f"Sandi 2FA belum diketahui (bukan {', '.join(candidates)}). Sedang menunggu reset: {reset_until_str}."
                }

            # Password belum diketahui dan belum di-reset
            await TelegramAccountModel.update_2fa_status(
                account_id=account_id,
                has_2fa=True,
                hint=hint,
                twofa_password=None,
                twofa_status="mismatch",
                twofa_reset_until=None
            )

            return {
                "status": "success",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "has_2fa": True,
                "twofa_password": None,
                "twofa_status": "mismatch",
                "twofa_reset_until": None,
                "hint": hint,
                "has_email": has_email,
                "email_address": email_address,
                "email_status": email_status,
                "message": f"Sandi 2FA belum tersimpan / tidak cocok dengan kandidat ({', '.join(candidates)})."
            }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            cl = self._active_clients.pop(account_id, None)
            if cl and cl.is_connected():
                try:
                    await cl.disconnect()
                except Exception:
                    pass
            await TelegramAccountModel.delete(account_id, user_id)
            return {
                "status": "error",
                "session_revoked": True,
                "account_deleted": True,
                "account_id": account_id,
                "message": "Akun Telegram telah mati/ter-revoke dan telah otomatis dihapus dari daftar akun."
            }
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            if is_session_dead_or_revoked(e):
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": f"Sesi akun mati/ter-revoke ({str(e)}) dan telah otomatis dihapus dari daftar akun."
                }
            return {"status": "error", "message": f"Gagal mengecek status 2FA: {str(e)}"}

    async def check_account_email(self, account_id: int, user_id: int) -> dict:
        """Queries Telegram GetPasswordRequest (+ optional GetPasswordSettingsRequest) to check login/recovery email."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "account_deleted": connect_res.get("account_deleted", False),
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": "Sesi tidak terotorisasi (mati/revoke) dan telah otomatis dihapus dari daftar akun."
                }

            pwd = await client(GetPasswordRequest())
            pwd_settings = None
            saved_pwd = account.get("twofa_password")
            if getattr(pwd, "has_password", False) and getattr(pwd, "has_recovery", False) and saved_pwd:
                try:
                    check_srp = pwd_mod.compute_check(pwd, str(saved_pwd))
                    pwd_settings = await client(GetPasswordSettingsRequest(password=check_srp))
                except Exception:
                    pwd_settings = None

            has_email, email_address, email_status, msg = self._extract_email_info(pwd, pwd_settings)
            await TelegramAccountModel.update_email_status(
                account_id=account_id,
                has_email=has_email,
                email_address=email_address,
                email_status=email_status
            )
            return {
                "status": "success",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "has_email": has_email,
                "email_address": email_address,
                "email_status": email_status,
                "login_email_pattern": getattr(pwd, "login_email_pattern", None),
                "has_recovery": bool(getattr(pwd, "has_recovery", False)),
                "email_unconfirmed_pattern": getattr(pwd, "email_unconfirmed_pattern", None),
                "message": msg,
            }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            cl = self._active_clients.pop(account_id, None)
            if cl and cl.is_connected():
                try:
                    await cl.disconnect()
                except Exception:
                    pass
            await TelegramAccountModel.delete(account_id, user_id)
            return {
                "status": "error",
                "session_revoked": True,
                "account_deleted": True,
                "account_id": account_id,
                "message": "Akun Telegram telah mati/ter-revoke dan telah otomatis dihapus dari daftar akun."
            }
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            if is_session_dead_or_revoked(e):
                cl = self._active_clients.pop(account_id, None)
                if cl and cl.is_connected():
                    try:
                        await cl.disconnect()
                    except Exception:
                        pass
                await TelegramAccountModel.delete(account_id, user_id)
                return {
                    "status": "error",
                    "session_revoked": True,
                    "account_deleted": True,
                    "account_id": account_id,
                    "message": f"Sesi akun mati/ter-revoke ({str(e)}) dan telah otomatis dihapus dari daftar akun."
                }
            return {"status": "error", "message": f"Gagal mengecek status email: {str(e)}"}

    async def check_all_accounts_email(self, user_id: int, account_ids: Optional[list[int]] = None) -> list[dict]:
        """Runs email checks on all or filtered user accounts in parallel."""
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if account_ids is not None:
            target_set = set(account_ids)
            accounts = [a for a in accounts if a["id"] in target_set]
        if not accounts:
            return []

        count_desc = f"{len(accounts)} Akun Terfilter" if account_ids is not None else f"Semua Akun ({len(accounts)})"
        release_after = len(accounts) > self.MAX_ACTIVE_CLIENTS

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            was_connected = bool(self._active_clients.get(acc_id) and self._active_clients[acc_id].is_connected())
            try:
                res = await self.check_account_email(acc_id, user_id)
                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "phone": acc.get("phone_number"),
                    "has_email": res.get("has_email"),
                    "email_address": res.get("email_address"),
                    "email_status": res.get("email_status"),
                    "status": res.get("status"),
                    "message": res.get("message"),
                }
            finally:
                if release_after:
                    await self._release_transient_client(acc_id, was_connected)

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dihentikan oleh pengguna",
            }

        return await self._run_parallel_bulk(
            "email",
            f"Cek Email ({count_desc})",
            accounts,
            _worker,
            delay_seconds=0.0,
            cancel_row_fn=_cancel_row,
        )

    async def reset_account_2fa(self, account_id: int, user_id: int) -> dict:
        """Explicitly requests a 2FA password reset from Telegram for an account."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            pwd = await client(GetPasswordRequest())
            if not pwd.has_password:
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=False,
                    hint=None,
                    twofa_password=None,
                    twofa_status="no_2fa",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": False,
                    "twofa_password": None,
                    "twofa_status": "no_2fa",
                    "twofa_reset_until": None,
                    "message": "Akun tidak memiliki password 2FA (Tanpa 2FA)."
                }

            hint = getattr(pwd, 'hint', None)
            pending_reset_date = getattr(pwd, 'pending_reset_date', None)

            reset_until_str = None
            if pending_reset_date:
                reset_until_str = pending_reset_date.strftime("%Y-%m-%d %H:%M:%S")
            else:
                try:
                    reset_res = await client(ResetPasswordRequest())
                    if isinstance(reset_res, account_types.ResetPasswordRequestedWait):
                        if reset_res.until_date:
                            reset_until_str = reset_res.until_date.strftime("%Y-%m-%d %H:%M:%S")
                        else:
                            reset_until_str = "Menunggu 7 Hari"
                    elif isinstance(reset_res, account_types.ResetPasswordOk):
                        await TelegramAccountModel.update_2fa_status(
                            account_id=account_id,
                            has_2fa=False,
                            hint=hint,
                            twofa_password=None,
                            twofa_status="no_2fa",
                            twofa_reset_until=None
                        )
                        return {
                            "status": "success",
                            "account_id": account_id,
                            "phone_number": account.get("phone_number"),
                            "display_name": account.get("display_name"),
                            "has_2fa": False,
                            "twofa_password": None,
                            "twofa_status": "no_2fa",
                            "twofa_reset_until": None,
                            "hint": hint,
                            "message": "Password langsung di-reset oleh Telegram (Tanpa 2FA)."
                        }
                    elif isinstance(reset_res, account_types.ResetPasswordFailedWait):
                        if reset_res.retry_date:
                            reset_until_str = reset_res.retry_date.strftime("%Y-%m-%d %H:%M:%S")
                        else:
                            reset_until_str = "Menunggu 7 Hari"
                    else:
                        reset_until_str = "Menunggu 7 Hari"
                except Exception as e:
                    reset_until_str = "Menunggu 7 Hari"

            await TelegramAccountModel.update_2fa_status(
                account_id=account_id,
                has_2fa=True,
                hint=hint,
                twofa_password=None,
                twofa_status="reset_pending",
                twofa_reset_until=reset_until_str
            )

            return {
                "status": "success",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "has_2fa": True,
                "twofa_password": None,
                "twofa_status": "reset_pending",
                "twofa_reset_until": reset_until_str,
                "hint": hint,
                "message": f"Reset 2FA berhasil diajukan ke Telegram: Menunggu 7 hari ({reset_until_str})."
            }
        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            await TelegramAccountModel.update_status(account_id, False)
            return {"status": "error", "message": "Akun Telegram telah dinonaktifkan / di-banned"}
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal mereset 2FA: {str(e)}"}

    async def check_all_accounts_2fa(
        self,
        user_id: int,
        account_ids: Optional[list[int]] = None,
        custom_passwords: Optional[list[str]] = None,
        include_defaults: bool = True,
    ) -> list[dict]:
        """Runs 2FA check on all or filtered user accounts in full parallel."""
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if account_ids is not None:
            target_set = set(account_ids)
            accounts = [a for a in accounts if a["id"] in target_set]
        if not accounts:
            return []

        count_desc = f"{len(accounts)} Akun Terfilter" if account_ids is not None else f"Semua Akun ({len(accounts)})"
        release_after = len(accounts) > self.MAX_ACTIVE_CLIENTS

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            was_connected = bool(self._active_clients.get(acc_id) and self._active_clients[acc_id].is_connected())
            try:
                res = await self.check_account_2fa(
                    acc_id,
                    user_id,
                    custom_passwords=custom_passwords,
                    include_defaults=include_defaults,
                )
                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "phone": acc.get("phone_number"),
                    "has_2fa": res.get("has_2fa"),
                    "twofa_password": res.get("twofa_password"),
                    "twofa_status": res.get("twofa_status"),
                    "twofa_reset_until": res.get("twofa_reset_until"),
                    "hint": res.get("hint"),
                    "has_email": res.get("has_email"),
                    "email_address": res.get("email_address"),
                    "email_status": res.get("email_status"),
                    "status": res.get("status"),
                    "message": res.get("message")
                }
            finally:
                if release_after:
                    await self._release_transient_client(acc_id, was_connected)

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "2fa",
            f"Cek 2FA ({count_desc})",
            accounts,
            _worker,
            delay_seconds=0.0,
            cancel_row_fn=_cancel_row,
        )

    async def _build_2fa_candidates(
        self,
        account: dict,
        user_id: int,
        current_password: Optional[str] = None
    ) -> list[str]:
        """Builds deduplicated list of candidate old 2FA passwords in priority order."""
        candidates = []
        if current_password and current_password.strip():
            candidates.append(current_password.strip())

        saved_pwd = account.get("twofa_password")
        if saved_pwd and str(saved_pwd) not in candidates:
            candidates.append(str(saved_pwd))

        for default_cand in ["0707", "26", "7", "466"]:
            if default_cand not in candidates:
                candidates.append(default_cand)

        try:
            user_known_pwds = await TelegramAccountModel.get_distinct_2fa_passwords(user_id)
            for kp in user_known_pwds:
                if kp not in candidates and len(candidates) < 10:
                    candidates.append(kp)
        except Exception:
            pass

        return candidates

    async def change_account_2fa(
        self,
        account_id: int,
        user_id: int,
        new_password: str,
        current_password: Optional[str] = None,
        hint: str = ""
    ) -> dict:
        """Sets or changes the 2FA (Cloud Password) for a single Telegram account."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        clean_new = (new_password or "").strip()
        if not clean_new:
            return {"status": "error", "message": "Sandi 2FA baru tidak boleh kosong"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            pwd = await client(GetPasswordRequest())
            has_2fa = bool(pwd.has_password)
            pending_reset_date = getattr(pwd, 'pending_reset_date', None)
            clean_hint = (hint or "").strip()

            # Case 1: Akun belum memiliki 2FA sama sekali -> langsung pasang sandi baru
            if not has_2fa:
                await client.edit_2fa(
                    current_password=None,
                    new_password=clean_new,
                    hint=clean_hint
                )
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=clean_hint or None,
                    twofa_password=clean_new,
                    twofa_status="matched",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": True,
                    "twofa_password": clean_new,
                    "twofa_status": "matched",
                    "hint": clean_hint or None,
                    "message": f"Berhasil memasang 2FA baru: '{clean_new}' (sebelumnya Tanpa 2FA)"
                }

            # Case 2: Akun sudah memiliki 2FA -> cari tahu sandi lama secara otomatis atau dari input
            candidates = await self._build_2fa_candidates(account, user_id, current_password)

            changed_from = None
            for cand in candidates:
                try:
                    await client.edit_2fa(
                        current_password=cand,
                        new_password=clean_new,
                        hint=clean_hint
                    )
                    changed_from = cand
                    break
                except PasswordHashInvalidError:
                    continue
                except FloodWaitError:
                    raise
                except Exception:
                    continue

            if changed_from is not None:
                if pending_reset_date:
                    try:
                        await client(DeclinePasswordResetRequest())
                    except Exception:
                        pass

                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=clean_hint or None,
                    twofa_password=clean_new,
                    twofa_status="matched",
                    twofa_reset_until=None
                )
                msg = (
                    f"Sandi 2FA diperbarui (tetap '{clean_new}')"
                    if changed_from == clean_new
                    else f"Berhasil ganti 2FA: '{changed_from}' ➔ '{clean_new}'"
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": True,
                    "twofa_password": clean_new,
                    "twofa_status": "matched",
                    "hint": clean_hint or None,
                    "message": msg
                }

            return {
                "status": "error",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "message": f"Gagal: Sandi 2FA lama tidak cocok (sudah dicoba: {', '.join(candidates)})"
            }

        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            await TelegramAccountModel.update_status(account_id, False)
            return {"status": "error", "message": "Akun Telegram telah dinonaktifkan / di-banned"}
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal mengganti 2FA: {str(e)}"}

    async def disable_account_2fa(
        self,
        account_id: int,
        user_id: int,
        current_password: Optional[str] = None
    ) -> dict:
        """Disables (turns off) 2FA Cloud Password for a single Telegram account."""
        account = await TelegramAccountModel.get_by_id(account_id, user_id)
        if not account:
            return {"status": "error", "message": "Akun tidak ditemukan"}

        client = self._active_clients.get(account_id)
        if not client or not client.is_connected():
            connect_res = await self.connect_account(account_id, user_id)
            if connect_res.get("status") != "success":
                return {
                    "status": "error",
                    "message": f"Gagal menghubungkan sesi akun: {connect_res.get('message', 'Sesi mati / kedaluwarsa')}"
                }
            client = self._active_clients.get(account_id)

        try:
            if not await client.is_user_authorized():
                await TelegramAccountModel.update_status(account_id, False)
                return {"status": "error", "message": "Sesi tidak terotorisasi atau sudah kedaluwarsa"}

            pwd = await client(GetPasswordRequest())
            has_2fa = bool(pwd.has_password)
            pending_reset_date = getattr(pwd, 'pending_reset_date', None)

            if not has_2fa:
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=False,
                    hint=None,
                    twofa_password=None,
                    twofa_status="no_2fa",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": False,
                    "twofa_password": None,
                    "twofa_status": "no_2fa",
                    "twofa_reset_until": None,
                    "hint": None,
                    "message": "Akun sudah tidak menggunakan 2FA"
                }

            candidates = await self._build_2fa_candidates(account, user_id, current_password)
            disabled_from = None
            for cand in candidates:
                try:
                    await client.edit_2fa(
                        current_password=cand,
                        new_password=None
                    )
                    disabled_from = cand
                    break
                except PasswordHashInvalidError:
                    continue
                except FloodWaitError:
                    raise
                except Exception:
                    continue

            if disabled_from is not None:
                if pending_reset_date:
                    try:
                        await client(DeclinePasswordResetRequest())
                    except Exception:
                        pass

                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=False,
                    hint=None,
                    twofa_password=None,
                    twofa_status="no_2fa",
                    twofa_reset_until=None
                )
                return {
                    "status": "success",
                    "account_id": account_id,
                    "phone_number": account.get("phone_number"),
                    "display_name": account.get("display_name"),
                    "has_2fa": False,
                    "twofa_password": None,
                    "twofa_status": "no_2fa",
                    "twofa_reset_until": None,
                    "hint": None,
                    "message": f"Berhasil mematikan 2FA (sandi lama: '{disabled_from}')"
                }

            return {
                "status": "error",
                "account_id": account_id,
                "phone_number": account.get("phone_number"),
                "display_name": account.get("display_name"),
                "message": f"Gagal mematikan 2FA: Sandi 2FA lama tidak cocok (sudah dicoba: {', '.join(candidates)})"
            }

        except (UserDeactivatedError, UserDeactivatedBanError, AuthKeyUnregisteredError):
            await TelegramAccountModel.update_status(account_id, False)
            return {"status": "error", "message": "Akun Telegram telah dinonaktifkan / di-banned"}
        except FloodWaitError as e:
            return {"status": "error", "message": f"Terkena FloodWait Telegram, tunggu {e.seconds} detik."}
        except Exception as e:
            return {"status": "error", "message": f"Gagal mematikan 2FA: {str(e)}"}

    async def change_accounts_2fa_bulk(
        self,
        user_id: int,
        new_password: str,
        current_password: Optional[str] = None,
        hint: str = "",
        account_ids: Optional[list[int]] = None,
        delay_seconds: int = 0
    ) -> list[dict]:
        """Changes or sets 2FA password across all target accounts in full parallel."""
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            res = await self.change_account_2fa(
                account_id=acc_id,
                user_id=user_id,
                new_password=new_password,
                current_password=current_password,
                hint=hint
            )
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res.get("status", "error"),
                "twofa_password": res.get("twofa_password"),
                "message": res.get("message", "")
            }

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "chg2fa",
            f"Ganti 2FA Massal (Sandi: {new_password})",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_seconds)),
            cancel_row_fn=_cancel_row,
        )

    async def disable_accounts_2fa_bulk(
        self,
        user_id: int,
        current_password: Optional[str] = None,
        account_ids: Optional[list[int]] = None,
        delay_seconds: int = 0
    ) -> list[dict]:
        """Disables (turns off) 2FA password across all target accounts in full parallel."""
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"
            res = await self.disable_account_2fa(
                account_id=acc_id,
                user_id=user_id,
                current_password=current_password
            )
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res.get("status", "error"),
                "has_2fa": res.get("has_2fa"),
                "twofa_status": res.get("twofa_status"),
                "message": res.get("message", "")
            }

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "dis2fa",
            "Matikan 2FA Massal",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_seconds)),
            cancel_row_fn=_cancel_row,
        )

    # ------------------ Session Export & Import ------------------

    async def export_sessions(self, user_id: int, account_ids: Optional[list[int]] = None) -> list[dict]:
        """Returns decrypted StringSessions of all or selected accounts for backup/export."""
        accounts = await TelegramAccountModel.list_by_user_with_sessions(user_id)
        if account_ids is not None:
            id_set = set(account_ids)
            accounts = [acc for acc in accounts if acc["id"] in id_set]
        exported = []
        for acc in accounts:
            raw_session = ""
            try:
                raw_session = encryption_service.decrypt(acc["session_string"])
            except Exception:
                raw_session = ""
            exported.append({
                "id": acc["id"],
                "phone_number": acc.get("phone_number"),
                "display_name": acc.get("display_name"),
                "username": acc.get("username"),
                "telegram_id": acc.get("telegram_id"),
                "is_active": bool(acc.get("is_active")),
                "has_2fa": acc.get("has_2fa"),
                "twofa_password": acc.get("twofa_password"),
                "twofa_hint": acc.get("twofa_hint"),
                "session_string": raw_session
            })
        return exported

    async def export_sessions_zip(self, user_id: int, account_ids: Optional[list[int]] = None) -> bytes:
        """Creates a ZIP archive containing only Telethon .session files per account."""
        data = await self.export_sessions(user_id, account_ids=account_ids)

        from services.session_importer import string_session_to_sqlite_bytes

        zip_buf = io.BytesIO()
        used_names = set()
        with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for acc in data:
                session_str = acc.get("session_string") or ""
                if not session_str:
                    continue

                raw_phone = (acc.get("phone_number") or "").replace("+", "").strip()
                raw_phone = re.sub(r'[^0-9]', '', raw_phone)
                tg_id = acc.get("telegram_id") or ""
                acc_id = acc.get("id")

                if raw_phone:
                    base_filename = raw_phone
                elif tg_id:
                    base_filename = f"tg_{tg_id}"
                else:
                    base_filename = f"account_{acc_id}"

                if base_filename in used_names:
                    base_filename = f"{base_filename}_{acc_id}"
                used_names.add(base_filename)

                sqlite_bytes = string_session_to_sqlite_bytes(session_str)
                if sqlite_bytes:
                    zf.writestr(f"{base_filename}.session", sqlite_bytes)

        zip_buf.seek(0)
        return zip_buf.getvalue()

    async def export_sessions_nicegram_zip(self, user_id: int, account_ids: Optional[list[int]] = None) -> bytes:
        """Creates a Nicegram-compatible ZIP archive containing account0, account1, etc. with tgnet.dat and session.json."""
        data = await self.export_sessions(user_id, account_ids=account_ids)
        from services.nicegram_converter import export_nicegram_zip
        return export_nicegram_zip(data)

    async def import_session_string(self, user_id: int, session_str: str, twofa_password: Optional[str] = None) -> dict:
        """Validates and imports a single StringSession into database (supports Telethon, Pyrogram, and AuthKey Hex:DC)."""
        s = session_str.strip()
        if not s:
            return {"status": "error", "message": "StringSession tidak boleh kosong"}

        # Auto-convert raw AuthKey Hex:DC format (<512_hex>:<dc>)
        if ':' in s and not s.startswith('1'):
            parts = s.split(':')
            if len(parts) == 2:
                p1, p2 = parts[0].strip(), parts[1].strip()
                from services.session_importer import hex_auth_key_to_string_session
                if len(p1) == 512 and p2.isdigit():
                    conv = hex_auth_key_to_string_session(p1, int(p2))
                    if conv:
                        s = conv
                elif len(p2) == 512 and p1.isdigit():
                    conv = hex_auth_key_to_string_session(p2, int(p1))
                    if conv:
                        s = conv

        # Auto-convert Pyrogram StringSession (v1/v2) into Telethon StringSession
        from services.session_importer import pyrogram_string_to_telethon_string
        pyro_conv = pyrogram_string_to_telethon_string(s)
        if pyro_conv:
            s = pyro_conv

        try:
            api_id, api_hash = self._get_credentials()
            client = TelegramClient(StringSession(s), api_id, api_hash)
            await client.connect()

            if not await client.is_user_authorized():
                await client.disconnect()
                return {"status": "error", "message": "StringSession tidak terotorisasi atau sudah kedaluwarsa"}

            me = await client.get_me()
            encrypted_session = encryption_service.encrypt(s)
            display_name = f"{me.first_name or ''} {me.last_name or ''}".strip()
            phone_number = me.phone
            if phone_number and not phone_number.startswith("+"):
                phone_number = f"+{phone_number}"

            account_id, is_updated = await TelegramAccountModel.upsert(
                user_id=user_id,
                session_string=encrypted_session,
                phone_number=phone_number,
                display_name=display_name,
                username=me.username,
                telegram_id=me.id,
                is_active=True
            )
            if twofa_password and twofa_password.strip():
                await TelegramAccountModel.update_2fa_status(
                    account_id=account_id,
                    has_2fa=True,
                    hint=None,
                    twofa_password=twofa_password.strip(),
                    twofa_status="matched",
                    twofa_reset_until=None
                )

            old_client = self._active_clients.get(account_id)
            if old_client and old_client != client:
                try:
                    await old_client.disconnect()
                except Exception:
                    pass
            self._active_clients[account_id] = client

            msg = f"Berhasil memperbarui sesi akun: {display_name or phone_number}!" if is_updated else f"Berhasil mengimpor akun baru: {display_name or phone_number}!"
            return {
                "status": "success",
                "account_id": account_id,
                "name": display_name,
                "phone": phone_number,
                "username": me.username,
                "is_updated": is_updated,
                "message": msg
            }
        except Exception as e:
            return {"status": "error", "message": f"Gagal memvalidasi StringSession: {str(e)}"}

    async def import_bulk_sessions(self, user_id: int, session_strings: list[str], twofa_password: Optional[str] = None) -> list[dict]:
        """Imports multiple StringSessions concurrently in full parallel."""
        cleaned_sessions = [s.strip() for s in session_strings if s and s.strip()]
        if not cleaned_sessions:
            return []
        return list(await asyncio.gather(*(
            self.import_session_string(user_id, s, twofa_password=twofa_password)
            for s in cleaned_sessions
        )))

    async def import_uploaded_sessions(
        self,
        user_id: int,
        files_data: list[tuple[str, bytes]],
        twofa_password: Optional[str] = None,
        default_twofa_password: Optional[str] = None
    ) -> dict:
        """Parses and imports multiple uploaded session files (.session, .zip, .txt, .json) in parallel."""
        from services.session_importer import extract_sessions_from_file

        effective_twofa = twofa_password or default_twofa_password

        all_extracted = []
        for filename, content in files_data:
            extracted = extract_sessions_from_file(filename, content, zip_password=effective_twofa)
            all_extracted.extend(extracted)

        if not all_extracted:
            return {
                "status": "error",
                "message": "Tidak ada sesi Telethon yang valid ditemukan di dalam file yang diunggah.",
                "total_files": len(files_data),
                "total_extracted": 0,
                "results": []
            }

        # Deduplicate by session string preserving order
        unique_sessions = []
        seen = set()
        for label, s in all_extracted:
            if s not in seen:
                seen.add(s)
                unique_sessions.append((label, s))

        async def _import_one(label: str, s: str) -> dict:
            res = await self.import_session_string(user_id, s, twofa_password=effective_twofa)
            res["source_file"] = label
            return res

        results = list(await asyncio.gather(*(_import_one(label, s) for label, s in unique_sessions)))
        success_count = sum(1 for r in results if r.get("status") == "success")
        failed_count = len(results) - success_count

        return {
            "status": "success",
            "total_files": len(files_data),
            "total_extracted": len(all_extracted),
            "unique_sessions": len(unique_sessions),
            "success_count": success_count,
            "failed_count": failed_count,
            "results": results,
            "message": f"Selesai mengimpor {len(unique_sessions)} sesi ({success_count} berhasil, {failed_count} gagal)."
        }

    # ------------------ Mass Profile Update ------------------

    async def update_profile_bulk(
        self,
        user_id: int,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        about: Optional[str] = None,
        name_mode: str = "fixed",  # "fixed", "numbered", "random_id", "keep"
        numbering_start: int = 1,
        photo_bytes: Optional[bytes] = None,
        photo_filename: str = "avatar.jpg",
        account_ids: Optional[list[int]] = None,
        delay_seconds: int = 0
    ) -> list[dict]:
        """Batch updates profile name, bio, and avatar across all target accounts in full parallel."""
        random_names = [
            ("Ahmad", "Fauzi"), ("Budi", "Santoso"), ("Dimas", "Pratama"), ("Eko", "Wahyu"),
            ("Fajar", "Hidayat"), ("Gilang", "Ramadhan"), ("Hadi", "Kusuma"), ("Indra", "Saputra"),
            ("Joko", "Susilo"), ("Kurnia", "Wijaya"), ("Lukman", "Hakim"), ("Muhammad", "Rizki"),
            ("Nanda", "Setiawan"), ("Oscar", "Firmansyah"), ("Panji", "Asmoro"), ("Rian", "Prasetyo"),
            ("Surya", "Aditama"), ("Teguh", "Wibowo"), ("Wahyu", "Nugroho"), ("Yoga", "Pratama"),
            ("Anisa", "Rahmawati"), ("Bella", "Safitri"), ("Citra", "Dewi"), ("Dian", "Puspitasari"),
            ("Eka", "Lestari"), ("Fitri", "Handayani"), ("Gita", "Permata"), ("Hesti", "Wulandari"),
            ("Indah", "Permatasari"), ("Kartika", "Sari"), ("Laras", "Ayuningtyas"), ("Maya", "Anggraini"),
            ("Nabila", "Putri"), ("Putri", "Kusuma"), ("Rani", "Maharani"), ("Siti", "Aisyah"),
            ("Tia", "Novitasari"), ("Ulfa", "Khadijah"), ("Vina", "Panduwinata"), ("Winda", "Amelia"),
            ("Aris", "Munandar"), ("Bayu", "Segara"), ("Cahyo", "Utomo"), ("Dicky", "Zulkarnain"),
            ("Farhan", "Maulana"), ("Galih", "Prakoso"), ("Hendra", "Gunawan"), ("Irfan", "Hakim"),
            ("Kevin", "Sanputra"), ("Mario", "Teguh")
        ]
        random.shuffle(random_names)

        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"

            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "status": "error",
                        "message": f"Gagal menghubungkan: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            try:
                actions_done = []

                target_fn = None
                target_ln = None
                if name_mode == "random_id":
                    pair = random_names[idx % len(random_names)]
                    target_fn = pair[0]
                    target_ln = pair[1]
                elif name_mode == "numbered":
                    num = numbering_start + idx
                    target_fn = f"{first_name or ''} {num}".strip() if first_name else f"Akun {num}"
                    target_ln = last_name or ""
                elif name_mode == "keep":
                    target_fn = None
                    target_ln = None
                else:  # "fixed"
                    target_fn = first_name
                    target_ln = last_name

                if target_fn is not None or target_ln is not None or about is not None:
                    kwargs = {}
                    if target_fn is not None and target_fn != "":
                        kwargs["first_name"] = target_fn
                    if target_ln is not None:
                        kwargs["last_name"] = target_ln
                    if about is not None and about != "":
                        kwargs["about"] = about[:70]

                    if kwargs:
                        await client(UpdateProfileRequest(**kwargs))
                        new_display = f"{kwargs.get('first_name', acc.get('display_name', ''))} {kwargs.get('last_name', '')}".strip()
                        if new_display:
                            await TelegramAccountModel.update_display_name(acc_id, new_display)
                        actions_done.append(f"Nama diubah ('{new_display}')")

                if photo_bytes:
                    file = await client.upload_file(io.BytesIO(photo_bytes), file_name=photo_filename)
                    await client(UploadProfilePhotoRequest(file=file))
                    actions_done.append("Foto profil diperbarui")

                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "status": "success",
                    "message": ", ".join(actions_done) if actions_done else "Tidak ada perubahan profil"
                }
            except FloodWaitError as e:
                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "status": "flood_wait",
                    "message": f"FloodWait: Tunggu {e.seconds} detik"
                }
            except Exception as e:
                return {
                    "account_id": acc_id,
                    "name": acc_name,
                    "status": "error",
                    "message": str(e)
                }

        return await self._run_parallel_bulk(
            "profile",
            "Update Profil Massal",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_seconds)),
        )

    # ------------------ Account Cleaner / Bersihkan Chat ------------------

    async def clean_account_dialogs(
        self,
        client: TelegramClient,
        leave_groups: bool = True,
        leave_channels: bool = True,
        delete_bots: bool = True,
        delete_pms: bool = True,
        max_dialogs: Optional[int] = None,
        delay_chat: float = 0.0,
        op_id: Optional[str] = None
    ) -> dict:
        """Fetches all dialogs (unlimited by default) and deletes / leaves them instantly in parallel batches."""
        stats = {
            "groups_left": 0,
            "channels_left": 0,
            "bots_deleted": 0,
            "pms_deleted": 0,
            "total_cleaned": 0,
            "errors": 0
        }

        try:
            dialogs = await client.get_dialogs(limit=max_dialogs)

            targets = []
            for dialog in dialogs:
                if dialog.is_group:
                    if leave_groups:
                        targets.append((dialog, "group"))
                elif dialog.is_channel:
                    if leave_channels:
                        targets.append((dialog, "channel"))
                elif dialog.is_user:
                    is_bot = getattr(dialog.entity, 'bot', False)
                    if is_bot and delete_bots:
                        targets.append((dialog, "bot"))
                    elif not is_bot and delete_pms:
                        targets.append((dialog, "pm"))

            if not targets:
                return {
                    "status": "success",
                    "stats": stats,
                    "message": "Tidak ada chat/grup/channel yang perlu dibersihkan (0 dialog)."
                }

            batch_size = 25 if delay_chat <= 0 else 1
            for i in range(0, len(targets), batch_size):
                if op_id and self._is_cancelled(op_id):
                    break

                batch = targets[i:i + batch_size]
                tasks = [
                    client.delete_dialog(d.input_entity, revoke=False)
                    for d, _ in batch
                ]
                batch_results = await asyncio.gather(*tasks, return_exceptions=True)

                flood_err = None
                for (_, category), res in zip(batch, batch_results):
                    if isinstance(res, FloodWaitError):
                        flood_err = res
                    elif isinstance(res, Exception):
                        stats["errors"] += 1
                    else:
                        stats["total_cleaned"] += 1
                        if category == "group":
                            stats["groups_left"] += 1
                        elif category == "channel":
                            stats["channels_left"] += 1
                        elif category == "bot":
                            stats["bots_deleted"] += 1
                        elif category == "pm":
                            stats["pms_deleted"] += 1

                if flood_err is not None:
                    return {
                        "status": "flood_wait",
                        "stats": stats,
                        "message": f"FloodWait setelah {stats['total_cleaned']} chat dibersihkan: tunggu {flood_err.seconds} detik."
                    }

                if delay_chat > 0 and (i + batch_size) < len(targets):
                    await self._interruptible_sleep(delay_chat, op_id)

            return {
                "status": "success",
                "stats": stats,
                "message": f"Selesai instan ({stats['total_cleaned']} chat): {stats['groups_left']} grup, {stats['channels_left']} channel, {stats['bots_deleted']} bot, {stats['pms_deleted']} PM dibersihkan."
            }
        except Exception as e:
            return {
                "status": "error",
                "stats": stats,
                "message": f"Gagal membaca dialog: {str(e)}"
            }

    async def clean_dialogs_bulk(
        self,
        user_id: int,
        leave_groups: bool = True,
        leave_channels: bool = True,
        delete_bots: bool = True,
        delete_pms: bool = True,
        account_ids: Optional[list[int]] = None,
        max_dialogs: Optional[int] = None,
        delay_chat: float = 0.0,
        delay_account: int = 0
    ) -> list[dict]:
        """Cleans dialogs across all target accounts concurrently in full parallel."""
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"

            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "status": "error",
                        "message": f"Gagal menghubungkan: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            res = await self.clean_account_dialogs(
                client=client,
                leave_groups=leave_groups,
                leave_channels=leave_channels,
                delete_bots=delete_bots,
                delete_pms=delete_pms,
                max_dialogs=max_dialogs,
                delay_chat=delay_chat,
                op_id=op_id
            )

            return {
                "account_id": acc_id,
                "name": acc_name,
                "status": res["status"],
                "stats": res.get("stats"),
                "message": res["message"]
            }

        return await self._run_parallel_bulk(
            "clean",
            "Bersihkan Chat Massal",
            accounts_to_process,
            _worker,
            delay_seconds=float(max(0, delay_account)),
        )

    # ------------------ Contact Cleaner (Hapus Kontak Sinkron) ------------------

    async def delete_contacts_single(self, client: TelegramClient) -> dict:
        """Deletes all synchronized cloud contacts and all contact entities from Telegram account in milliseconds."""
        try:
            # 1. Reset saved contacts from Telegram cloud servers (instant)
            try:
                await client(ResetSavedRequest())
            except Exception:
                pass

            # 2. Fetch current contacts to delete mutual/explicit contact entries
            contacts_res = await client(GetContactsRequest(hash=0))
            deleted_count = 0

            if contacts_res and hasattr(contacts_res, 'users') and contacts_res.users:
                input_users = []
                for u in contacts_res.users:
                    if hasattr(u, 'id') and hasattr(u, 'access_hash'):
                        input_users.append(InputUser(u.id, u.access_hash))
                    else:
                        input_users.append(u)

                if input_users:
                    deleted_count = len(input_users)
                    # Delete all contacts simultaneously in 1 batch call (milidetik)
                    await client(DeleteContactsRequest(id=input_users))

            return {
                "status": "success",
                "deleted_count": deleted_count,
                "message": f"Berhasil menghapus kontak sinkron & {deleted_count} kontak akun"
            }
        except FloodWaitError as e:
            return {
                "status": "flood_wait",
                "deleted_count": 0,
                "message": f"FloodWait: Tunggu {e.seconds} detik"
            }
        except Exception as e:
            return {
                "status": "error",
                "deleted_count": 0,
                "message": f"Gagal menghapus kontak: {str(e)}"
            }

    async def delete_contacts_bulk(
        self,
        user_id: int,
        account_ids: Optional[list[int]] = None,
        delay_ms: int = 0
    ) -> list[dict]:
        """Deletes synchronized and saved contacts across all target accounts in full parallel."""
        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"

            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "phone": acc.get("phone_number"),
                        "status": "error",
                        "deleted_count": 0,
                        "message": f"Gagal menghubungkan: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            res = await self.delete_contacts_single(client)
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res["status"],
                "deleted_count": res.get("deleted_count", 0),
                "message": res["message"]
            }

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "deleted_count": 0,
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "contacts",
            "Hapus Kontak Sinkron Massal",
            accounts_to_process,
            _worker,
            delay_seconds=max(0, delay_ms) / 1000.0,
            cancel_row_fn=_cancel_row,
        )

    @staticmethod
    def _normalize_username(raw: str) -> str:
        s = (raw or "").strip()
        s = re.sub(r'^https?://(www\.)?t\.me/', '', s, flags=re.IGNORECASE)
        s = re.sub(r'^t\.me/', '', s, flags=re.IGNORECASE)
        s = s.split('?')[0].split('/')[0].strip().lstrip('@')
        return s

    async def save_contacts_by_username_single(
        self,
        client: TelegramClient,
        usernames: list[str],
        first_name: str = "",
        last_name: str = "",
    ) -> dict:
        """Saves one or more Telegram users to account contacts by @username."""
        saved_count = 0
        failed_items = []
        fn_custom = (first_name or "").strip()
        ln_custom = (last_name or "").strip()

        for uname in usernames:
            try:
                entity = await client.get_entity(uname)
                if not hasattr(entity, "id") or not hasattr(entity, "access_hash") or getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False):
                    failed_items.append(f"@{uname}: bukan akun user")
                    continue

                target_fn = fn_custom or getattr(entity, "first_name", None) or uname
                target_ln = ln_custom if fn_custom else (ln_custom or getattr(entity, "last_name", None) or "")
                target_phone = getattr(entity, "phone", None) or ""

                await client(AddContactRequest(
                    id=InputUser(entity.id, entity.access_hash),
                    first_name=target_fn[:64],
                    last_name=target_ln[:64],
                    phone=target_phone,
                    add_phone_privacy_exception=False,
                ))
                saved_count += 1
            except FloodWaitError as e:
                failed_items.append(f"@{uname}: FloodWait {e.seconds}s")
                return {
                    "status": "flood_wait" if saved_count == 0 else "partial",
                    "saved_count": saved_count,
                    "failed_count": len(usernames) - saved_count,
                    "message": f"Tersimpan {saved_count}/{len(usernames)} (terhenti FloodWait {e.seconds} detik)"
                }
            except Exception as e:
                failed_items.append(f"@{uname}: {str(e)}")

        if saved_count == len(usernames):
            return {
                "status": "success",
                "saved_count": saved_count,
                "failed_count": 0,
                "message": f"Berhasil menyimpan {saved_count} kontak"
            }
        if saved_count > 0:
            return {
                "status": "partial",
                "saved_count": saved_count,
                "failed_count": len(failed_items),
                "message": f"Tersimpan {saved_count}/{len(usernames)} ({'; '.join(failed_items[:2])})"
            }
        return {
            "status": "error",
            "saved_count": 0,
            "failed_count": len(failed_items),
            "message": f"Gagal: {'; '.join(failed_items[:2])}" if failed_items else "Gagal menyimpan kontak"
        }

    async def save_contacts_by_username_bulk(
        self,
        user_id: int,
        usernames: list[str],
        first_name: str = "",
        last_name: str = "",
        account_ids: Optional[list[int]] = None,
        delay_ms: int = 0,
    ) -> list[dict]:
        """Saves contacts by username across all target accounts in full parallel."""
        cleaned_usernames = []
        seen = set()
        for raw in usernames:
            for part in re.split(r'[\s,;]+', raw or ''):
                u = self._normalize_username(part)
                if u and u.lower() not in seen:
                    seen.add(u.lower())
                    cleaned_usernames.append(u)

        if not cleaned_usernames:
            return [{"status": "error", "saved_count": 0, "message": "Daftar username kosong atau tidak valid"}]

        all_accounts = await TelegramAccountModel.list_by_user(user_id)
        if account_ids:
            target_set = set(account_ids)
            accounts_to_process = [acc for acc in all_accounts if acc["id"] in target_set]
        else:
            accounts_to_process = all_accounts

        if not accounts_to_process:
            return [{"status": "error", "saved_count": 0, "message": "Tidak ada akun Telegram yang dipilih"}]

        async def _worker(idx: int, acc: dict, op_id: str) -> dict:
            acc_id = acc["id"]
            acc_name = acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc_id}"

            client = self._active_clients.get(acc_id)
            if not client or not client.is_connected():
                connect_res = await self.connect_account(acc_id, user_id)
                if connect_res.get("status") != "success":
                    return {
                        "account_id": acc_id,
                        "name": acc_name,
                        "phone": acc.get("phone_number"),
                        "status": "error",
                        "saved_count": 0,
                        "message": f"Gagal menghubungkan: {connect_res.get('message')}"
                    }
                client = self._active_clients.get(acc_id)

            res = await self.save_contacts_by_username_single(
                client,
                cleaned_usernames,
                first_name=first_name,
                last_name=last_name,
            )
            return {
                "account_id": acc_id,
                "name": acc_name,
                "phone": acc.get("phone_number"),
                "status": res["status"],
                "saved_count": res.get("saved_count", 0),
                "message": res["message"]
            }

        def _cancel_row(idx: int, acc: dict) -> dict:
            return {
                "account_id": acc["id"],
                "name": acc.get("display_name") or acc.get("phone_number") or f"Akun #{acc['id']}",
                "phone": acc.get("phone_number"),
                "status": "cancelled",
                "saved_count": 0,
                "message": "Proses dihentikan oleh pengguna"
            }

        return await self._run_parallel_bulk(
            "save_contacts",
            "Save Kontak Berdasarkan Username",
            accounts_to_process,
            _worker,
            delay_seconds=max(0, delay_ms) / 1000.0,
            cancel_row_fn=_cancel_row,
        )

    async def initialize(self):
        """Called on app startup."""
        pass

    async def disconnect_all(self):
        """Called on app shutdown: cleanly disconnects all running Telegram clients."""
        for client in list(self._active_clients.values()):
            try:
                await client.disconnect()
            except Exception:
                pass
        self._active_clients.clear()

client_manager = ClientManager()
