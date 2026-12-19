"""Run inside a candidate OpenViking image, with only disposable state."""

import asyncio
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from fastapi import FastAPI
import httpx
from openviking.models.embedder.base import DenseEmbedderBase, EmbedResult
from openviking.server.auth import get_request_context
from openviking.server.dependencies import set_service
from openviking.server.identity import RequestContext, Role
from openviking.server.routers.pack import router as pack_router
from openviking.service.core import OpenVikingService
from openviking.storage.ovpack import operations as ovpack_operations
from openviking.storage.ovpack.operations import (
    base_name_from_entries,
    is_backup_package,
    read_manifest,
    validate_manifest_content,
    validate_manifest_root_matches_zip,
)
from openviking_cli.exceptions import InvalidArgumentError, PermissionDeniedError
from openviking_cli.session.user_id import UserIdentifier
from openviking_cli.utils.config import OpenVikingConfigSingleton
from openviking_cli.utils.config.embedding_config import EmbeddingConfig



class FixtureEmbedder(DenseEmbedderBase):
    def __init__(self):
        super().__init__(model_name="synthetic")

    def get_dimension(self):
        return 8

    def embed(self, text, is_query=False):
        return EmbedResult(dense_vector=[0.1] * 8)


class MultiUserKeyManager:
    async def get_account(self, account_id):
        return {"account_id": account_id, "user_count": 3}

    async def get_user_membership(self, account_id, user_id):
        return {"account_id": account_id, "user_id": user_id, "role": Role.ADMIN}


async def check_backup(work):
    OpenVikingConfigSingleton.initialize(config_dict={
        "storage": {
            "workspace": str(work),
            "agfs": {"backend": "local"},
            "vectordb": {"backend": "local"},
        },
        "embedding": {"dense": {
            "provider": "openai", "model": "synthetic", "dimension": 8,
            "api_key": token_urlsafe(24),
        }},
    })
    owner = UserIdentifier.the_default_user("fixture-owner")
    admin = RequestContext(user=owner, role=Role.ADMIN)
    output = work / "backup.ovpack"
    with patch.object(EmbeddingConfig, "get_embedder", lambda _: FixtureEmbedder()):
        service = OpenVikingService(path=str(work), user=owner)
        await service.initialize()
        try:
            # Newer runtimes prepare shared services in initialize(), but do
            # not consume the bootstrap work until recovery and startup.
            if hasattr(service, "recover") and hasattr(service, "start_background"):
                await service.recover()
                await service.start_background()
            set_service(service)
            queues = await service.resources.wait_processed()
            if any(q["error_count"] for q in queues.values()):
                raise RuntimeError("OpenViking bootstrap queue reported an error")
            # Do not repair the fixture. The candidate must export the state it
            # generated itself, including any files seeded on account bootstrap,
            # through the HTTP /api/v1/pack/backup route on a multi-user account.
            app = FastAPI()
            app.include_router(pack_router)
            app.state.api_key_manager = MultiUserKeyManager()
            app.dependency_overrides[get_request_context] = lambda: admin
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                try:
                    response = await client.post(
                        "/api/v1/pack/backup",
                        json={"include_vectors": True},
                    )
                except PermissionDeniedError as error:
                    raise SystemExit(
                        f"Multi-user OVPack backup rejected by /api/v1/pack/backup: {error}"
                    ) from None
                except InvalidArgumentError as error:
                    if error.details.get("missing_record_count", 0) > 0:
                        raise SystemExit("OpenViking startup left an incomplete vector index") from None
                    raise
            if response.status_code != 200:
                raise SystemExit(
                    f"HTTP POST /api/v1/pack/backup failed for multi-user account: status={response.status_code}"
                )
            output.write_bytes(response.content)
            with ZipFile(output) as archive:
                entries = archive.infolist()
                root = base_name_from_entries(entries)
                manifest = read_manifest(archive, root)
                validate_manifest_root_matches_zip(manifest, root)
                if not is_backup_package(manifest) or archive.testzip() is not None:
                    raise RuntimeError("Expected a valid native OpenViking backup package")
                validated = validate_manifest_content(archive, manifest, entries, root)
                if isinstance(validated, list):
                    record_count = len(validated)
                    dense_count = len(ovpack_operations.read_dense_vectors(archive, manifest, root, validated))
                else:
                    record_count = validated.record_count
                    dense_count = validated.dense_count
                if not record_count or not dense_count:
                    raise RuntimeError("Native backup did not include index records and dense vectors")
        finally:
            await service.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="ov-upgrade-") as tmp:
        asyncio.run(asyncio.wait_for(check_backup(Path(tmp)), timeout=90))
    print("OpenViking startup produced a complete native vector-inclusive backup")
