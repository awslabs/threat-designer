import base64
import copy
import datetime
import decimal
import hashlib
import json
import os
import time
import uuid
import boto3
from aws_lambda_powertools import Logger, Tracer
from botocore.config import Config
from botocore.exceptions import ClientError
from exceptions.exceptions import (
    InternalError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
    ConflictError,
)
from services.space_service import check_space_access
from utils.utils import create_dynamodb_item

STATE = os.environ.get("JOB_STATUS_TABLE")
FUNCTION = os.environ.get("THREAT_MODELING_LAMBDA")
AGENT_CORE_RUNTIME = os.environ.get("THREAT_MODELING_AGENT")
AGENT_TABLE = os.environ.get("AGENT_STATE_TABLE")
BACKUP_TABLE = os.environ.get("BACKUP_TABLE")
AGENT_TRAIL_TABLE = os.environ.get("AGENT_TRAIL_TABLE")
SHARING_TABLE = os.environ.get("SHARING_TABLE")
ARCHITECTURE_BUCKET = os.environ.get("ARCHITECTURE_BUCKET")
REGION = os.environ.get("REGION")
dynamodb = boto3.resource("dynamodb")
lambda_client = boto3.client("lambda")
s3_client = boto3.client("s3")
agent_core_client = boto3.client("bedrock-agentcore")


s3_pre = boto3.client(
    "s3",
    region_name=REGION,
    endpoint_url=f"https://s3.{REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)
LOG = Logger(serialize_stacktrace=False)
tracer = Tracer()

table = dynamodb.Table(STATE)
trail_table = dynamodb.Table(AGENT_TRAIL_TABLE)
backup_table = dynamodb.Table(BACKUP_TABLE)


def convert_decimals(obj):
    """Recursively converts Decimal to float or int in a dictionary."""
    if isinstance(obj, list):
        return [convert_decimals(i) for i in obj]
    elif isinstance(obj, dict):
        return {k: convert_decimals(v) for k, v in obj.items()}
    elif isinstance(obj, decimal.Decimal):
        return (
            int(obj) if obj % 1 == 0 else float(obj)
        )  # Convert to int if it's a whole number
    else:
        return obj


def generate_random_uuid():
    return str(uuid.uuid4())


def calculate_content_hash(data):
    """
    Calculate a hash of the threat model content to detect actual changes.

    This excludes metadata fields like timestamps, lock info, etc. and only
    hashes the actual threat model content (threats, assets, flows, etc.)

    Parameters:
    data (dict): The threat model data

    Returns:
    str: SHA256 hash of the content
    """
    # Extract only the content fields that matter for change detection
    content_fields = {
        "description": data.get("description"),
        "assumptions": data.get("assumptions"),
        "threat_list": data.get("threat_list"),
        "assets": data.get("assets"),
        "system_architecture": data.get("system_architecture"),
    }

    # Convert to JSON string with sorted keys for consistent hashing
    content_json = json.dumps(content_fields, sort_keys=True, default=str)

    # Calculate SHA256 hash
    return hashlib.sha256(content_json.encode("utf-8")).hexdigest()


def delete_s3_object(object_key, bucket_name=ARCHITECTURE_BUCKET):
    """
    Delete an object from an S3 bucket

    Parameters:
    bucket_name (str): Name of the S3 bucket
    object_key (str): Key/path of the object to delete

    Returns:
    dict: Response from S3 delete operation
    """
    try:
        s3_client = boto3.client("s3")
        response = s3_client.delete_object(Bucket=bucket_name, Key=object_key)
        return response

    except ClientError as e:
        print(f"Error deleting object {object_key} from bucket {bucket_name}: {e}")
        raise


def update_dynamodb_item(
    table,
    key,
    update_attrs,
    owner,
    locked_attributes=["owner", "s3_location", "s3_locations", "job_id"],
):
    """
    Update an item in DynamoDB table with owner validation and attribute locking

    Parameters:
    table_name (str): Name of the DynamoDB table
    key (dict): Primary key of the item to update
    update_attrs (dict): Attributes to update and their new values
    owner (str): Owner attempting to update the item
    locked_attributes (list): List of attribute names that should not change
    """

    # Remove locked attributes from update_attrs
    update_attrs = {k: v for k, v in update_attrs.items() if k not in locked_attributes}

    # Create expression attribute names for reserved words
    expression_names = {}
    for attr in locked_attributes + list(update_attrs.keys()):
        expression_names[f"#attr_{attr}"] = attr

    # Add owner to expression names
    expression_names["#owner"] = "owner"

    # Build condition expression to check owner and ensure locked attributes haven't changed
    owner_condition = "#owner = :current_owner"
    locked_conditions = [
        f"attribute_not_exists(#attr_{attr}) OR #attr_{attr} = :old_{attr}"
        for attr in locked_attributes
    ]
    condition_expression = owner_condition + " AND " + " AND ".join(locked_conditions)

    try:
        # Get current values for locked attributes
        current_item = table.get_item(Key=key)["Item"]
        expression_values = {
            ":current_owner": owner,  # Add owner check
            # .get: records created before multi-file support have no s3_locations,
            # and attribute_not_exists in the condition covers the missing case.
            **{f":old_{attr}": current_item.get(attr) for attr in locked_attributes},
        }

        # Add update values
        for i, (attr, value) in enumerate(update_attrs.items()):
            expression_values[f":val{i}"] = value

        # Build update expression using expression attribute names
        update_expression = "SET " + ", ".join(
            [f"#attr_{k} = :val{i}" for i, k in enumerate(update_attrs.keys())]
        )

        response = table.update_item(
            Key=key,
            UpdateExpression=update_expression,
            ConditionExpression=condition_expression,
            ExpressionAttributeValues=expression_values,
            ExpressionAttributeNames=expression_names,
            ReturnValues="ALL_NEW",
        )
        return convert_decimals(response.get("Attributes"))

    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise UnauthorizedError(
                "Update rejected: Owner validation failed or locked attributes cannot be modified"
            )
        else:
            print(f"Error updating item: {e}")
        raise


def get_all_by_owner(table, owner: str):
    """
    Retrieves all items from DynamoDB table that match the specified owner using the owner-job-index.

    Args:
        table: DynamoDB table object
        owner (str): Owner identifier to query for

    Returns:
        list: List of dictionary items matching the owner. Empty list if no matches found.

    Raises:
        InternalError: If DynamoDB query fails
    """
    try:
        query_params = {
            "IndexName": "owner-job-index",
            "KeyConditionExpression": "#owner = :owner_value",
            "ProjectionExpression": _CATALOG_PROJECTION,
            "ExpressionAttributeNames": {**_CATALOG_PROJECTION_NAMES},
            "ExpressionAttributeValues": {":owner_value": owner},
        }

        all_items = []
        while True:
            response = table.query(**query_params)
            all_items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_params["ExclusiveStartKey"] = last_key

        return all_items
    except Exception as e:
        LOG.error(e)
        raise InternalError(e)


def delete_dynamodb_item(table, key, owner):
    """
    Delete an item from DynamoDB table only if owner matches

    Parameters:
    table (boto3.resource.Table): DynamoDB table resource
    key (dict): Primary key of the item to delete
    owner (str): Owner attempting to delete the item
    """
    try:
        # Create condition expression to check owner
        condition_expression = "#owner = :owner"

        response = table.delete_item(
            Key=key,
            ConditionExpression=condition_expression,
            ExpressionAttributeNames={"#owner": "owner"},
            ExpressionAttributeValues={":owner": owner},
        )
        return response

    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise UnauthorizedError("Delete rejected: Owner validation failed")
        else:
            print(f"Error deleting item: {e}")
        raise


def _upload_key_prefix(owner):
    if not owner or "/" in owner:
        raise UnauthorizedError("Caller identity is required")
    return f"{owner}/"


def _validate_upload_keys(owner, keys):
    """Reject S3 keys the caller was not issued by /threat-designer/upload.

    The record's keys are what delete_tm deletes and what the download endpoint signs,
    and both authorize against the record rather than the object. Accepting any key
    would let a user who has seen someone else's key (a collaborator, or one who has
    since been removed) attach it to a model of their own, then delete it or keep
    downloading it. generate_presigned_url prefixes every key with the uploader's id,
    so ownership is checked here without a lookup.
    """
    prefix = _upload_key_prefix(owner)
    for key in keys:
        if not isinstance(key, str) or not key.startswith(prefix):
            raise UnauthorizedError("Architecture diagram was not uploaded by caller")
        try:
            uuid.UUID(key[len(prefix) :])
        except ValueError:
            raise UnauthorizedError("Architecture diagram was not uploaded by caller")


@tracer.capture_method
def invoke_lambda(owner, payload):
    iteration = payload.get("iteration")
    # Reasoning levels run 1-4; there is no "off" level. The agent normalizes a
    # legacy 0 from an older client up to the minimum.
    reasoning = payload.get("reasoning", 1)
    instructions = payload.get("instructions", None)
    is_replay = payload.get("replay", False)
    is_version = payload.get("version", False)
    image_type = payload.get("image_type", None)
    application_type = payload.get("application_type", "hybrid")
    methodology = payload.get("methodology", "stride")
    space_id = payload.get("space_id") or None

    if space_id and owner != "MCP":
        check_space_access(space_id, owner)

    # replay rewrites the target job in place; version forks it into a new job. Setting
    # both makes the supplied id mean two different things, and the two halves of the
    # system disagree about which wins: this function would pick the replay id while
    # the agent takes the version branch.
    if is_replay and is_version:
        raise ValidationError("'replay' and 'version' cannot both be set")

    # Replay re-runs on the keys already stored on the record (the agent reads them
    # from there), so a caller-supplied key is dropped rather than validated. Every
    # other request carries a fresh upload, which must be the caller's own.
    if is_replay:
        s3_location, s3_locations = None, []
    else:
        # Support both single s3_location (backward compat) and s3_locations (multi-file)
        s3_locations = payload.get("s3_locations") or []
        s3_location = payload.get("s3_location")
        if not isinstance(s3_locations, list):
            raise ValidationError("'s3_locations' must be a list")
        if not s3_location and s3_locations:
            s3_location = s3_locations[0]  # Use first file for backward compatibility
        if not s3_locations and s3_location:
            s3_locations = [s3_location]
        _validate_upload_keys(
            owner, [s3_location, *s3_locations] if s3_locations else []
        )

    target_id = payload.get("id")
    if (is_replay or is_version) and not target_id:
        raise ValidationError("'id' is required when 'replay' or 'version' is set")

    # Both flags act on a caller-supplied job id, so the caller has to be authorized
    # against that job before anything is written. Replay needs EDIT because it
    # overwrites the record; version only reads the parent.
    #
    # mirror_sharing copies the parent's collaborator roster onto the new version. It
    # needs no further check: get_collaborators already exposes that roster to anyone
    # with access, so require_access below is the whole boundary.
    target_access = None
    if (is_replay or is_version) and owner != "MCP":
        from utils.authorization import require_access

        target_access = require_access(
            target_id, owner, required_level="EDIT" if is_replay else "READ_ONLY"
        )

    # Replay rewrites the threat model wholesale. Every other EDIT-level write goes
    # through the edit lock, so refuse to run over another user's in-flight edits. The
    # caller does not have to hold the lock themselves: replay is not an edit-mode
    # action in the UI, so requiring one would mean acquiring a lock just to re-run.
    #
    # This is a pre-check, not a mutual exclusion: the lock can still be taken in the
    # window between here and the agent's finalize, which would lose that user's save.
    # Closing that needs the replay to hold the lock for the whole run, which is a
    # bigger change to how locks are modelled. MCP is included because stomping an
    # editor's work is not an authorization question and MCP cannot hold a lock.
    if is_replay:
        from services.lock_service import get_lock_status

        lock_status = get_lock_status(target_id)
        if lock_status.get("locked") and lock_status.get("user_id") != owner:
            holder = lock_status.get("username") or "Another user"
            raise ConflictError(
                {
                    "message": (
                        f"{holder} is editing this threat model. Replaying now would "
                        "discard their unsaved changes."
                    ),
                    "held_by": lock_status.get("user_id"),
                    "username": lock_status.get("username"),
                    "since": lock_status.get("since"),
                }
            )

    if is_replay:
        id = target_id
    else:
        id = generate_random_uuid()

    # Version-specific fields
    previous_job_id = target_id if is_version else None
    mirror_attack_trees = (
        payload.get("mirror_attack_trees", False) if is_version else False
    )
    mirror_sharing = payload.get("mirror_sharing", False) if is_version else False

    description = payload.get("description", " ")
    assumptions = payload.get("assumptions", [])
    title = payload.get("title", " ")
    session_id = str(uuid.uuid4())
    LOG.info(f"Agent invoked with session: {session_id}")

    try:
        # Step 1: Reset any cancelled flag and set state to START
        current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Replay needs the target's content for the backup, and both replay and version
        # need its owner. This repeats the read require_access already did; threading the
        # item out of check_access would remove it.
        target_item = None
        if is_replay or is_version:
            agent_table = dynamodb.Table(AGENT_TABLE)
            target_item = agent_table.get_item(Key={"job_id": target_id}).get("Item")

        # A replay keeps the job it re-runs, and a version belongs to the owner of the
        # model it forks, because the agent's finalize reads owner off the parent.
        # Creating either under the caller would flip ownership partway through the run.
        #
        # On the status row `owner` is the threat model's owner, which delete_tm
        # authorizes its stop-execution step against, while execution_owner is whoever
        # started this run. Overwriting owner with the caller would stop the real owner
        # from cancelling a run on their own model, and delete_tm swallows that failure
        # and deletes the model anyway, leaving the run writing to a deleted job_id.
        # `or` rather than a get() default: writers strip None values, so a record whose
        # owner was ever None has the key present-but-empty in some deployments.
        model_owner = (target_item.get("owner") or owner) if target_item else owner

        state_item = {
            "id": id,
            "state": "START",
            "owner": model_owner,
            "session_id": session_id,
            "execution_owner": owner,
            "updated_at": current_time,
        }
        if is_version and previous_job_id:
            state_item["parent_id"] = previous_job_id
            state_item["mirror_attack_trees"] = mirror_attack_trees
        table.put_item(Item=state_item)
        LOG.info(f"State initialized to START for job {id}")

        # Step 2: If this is a replay, store backup in the dedicated backup table
        if is_replay:
            if target_item:
                _store_replay_backup(id, target_item)
            else:
                LOG.warning(f"Item not found for backup during replay: {id}")

        # Step 2b: If version with mirror_sharing, copy sharing records from parent
        if is_version and mirror_sharing and previous_job_id:
            _copy_sharing_records(previous_job_id, id, skip_user_id=model_owner)

        # A collaborator who versions someone else's model does not own the fork, so
        # grant them the access they need to reach what they just created. Skipped when
        # they are the owner, since a sharing record naming the owner is rejected
        # everywhere else and ownership already covers it.
        #
        # The grant mirrors what they hold on the parent. Versioning only requires
        # READ_ONLY, so granting a fixed EDIT would let a read-only collaborator write to
        # a model in the owner's catalog. It runs after the roster copy so that it wins
        # over a mirrored record for the same user.
        if is_version and owner != "MCP" and owner != model_owner:
            granted_level = (target_access or {}).get("access_level") or "READ_ONLY"
            if granted_level == "OWNER":
                granted_level = "EDIT"
            _grant_creator_access(id, model_owner, owner, granted_level)

        # Step 3: Invoke the agent
        agent_input = {
            "s3_location": s3_location,
            "s3_locations": s3_locations,
            "id": id,
            "reasoning": reasoning,
            "iteration": iteration,
            "description": description,
            "assumptions": assumptions,
            "owner": owner,
            "title": title,
            "replay": is_replay,
            "instructions": instructions,
            "image_type": image_type,
            "application_type": application_type,
            "methodology": methodology,
            "space_id": space_id,
        }

        if is_version:
            agent_input["version"] = True
            agent_input["previous_job_id"] = previous_job_id
            agent_input["mirror_attack_trees"] = mirror_attack_trees

        agent_core_client.invoke_agent_runtime(
            agentRuntimeArn=AGENT_CORE_RUNTIME,
            runtimeSessionId=session_id,
            payload=json.dumps({"input": agent_input}),
        )

        agent_state = {
            "job_id": id,
            "s3_location": s3_location,
            "s3_locations": s3_locations,
            "owner": model_owner,
            "title": title,
            "retry": reasoning,
        }
        if space_id:
            agent_state["space_id"] = space_id
        if is_version and previous_job_id:
            agent_state["parent_id"] = previous_job_id

        if not is_replay:
            # No is_shared here: create_dynamodb_item writes a fixed field list that
            # drops it, and nothing in the codebase reads the flag anyway.
            create_dynamodb_item(agent_state, AGENT_TABLE)

        return {"id": id}
    except Exception as e:
        LOG.error(e)
        # Update state to FAILED on error
        try:
            current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
            table.update_item(
                Key={"id": id},
                UpdateExpression="SET #state = :state, #updated_at = :updated_at",
                ExpressionAttributeNames={
                    "#state": "state",
                    "#updated_at": "updated_at",
                },
                ExpressionAttributeValues={
                    ":state": "FAILED",
                    ":updated_at": current_time,
                },
            )
            LOG.info(f"State updated to FAILED for job {id}")
        except Exception as update_error:
            LOG.error(f"Failed to update state to FAILED: {update_error}")
        raise InternalError(e)


def _store_replay_backup(job_id, item):
    """
    Keep a pre-replay copy of a threat model so restore() can undo the replay.

    The write is unconditional, which means the slot always holds the state from just
    before the most recent replay. That is what both consumers expect: the UI offers
    "Restore previous version", and delete_session auto-restores when a user stops a
    run. Preserving older replays as well would need a backup key per replay, and the
    table is hash-only on job_id (infra/dynamodb.tf), so adding a sort key would replace
    it and destroy existing backups on apply.

    Args:
        job_id: The threat model being replayed.
        item: Its current agent-table record, copied verbatim.
    """
    backup_table.put_item(Item=copy.deepcopy(item))
    LOG.info(f"Backup stored in backup table for job_id: {job_id}")


def _grant_creator_access(job_id, model_owner, creator, access_level):
    """
    Give the creator of a version access to it when they are not its owner.

    A version belongs to the owner of the model it forks, so a collaborator who creates
    one would otherwise have no way to reach it.

    Args:
        job_id: The new version.
        model_owner: Who owns it, i.e. the parent's owner.
        creator: The caller who asked for the version.
        access_level: What the creator holds on the parent, mirrored onto the fork so
            versioning cannot widen their access.
    """
    sharing_table = dynamodb.Table(SHARING_TABLE)
    sharing_table.put_item(
        Item={
            "threat_model_id": job_id,
            "user_id": creator,
            "access_level": access_level,
            "shared_by": model_owner,
            "shared_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "owner": model_owner,
        }
    )
    LOG.info(f"Granted creator {creator} {access_level} access on version {job_id}")


def _copy_sharing_records(source_job_id, target_job_id, skip_user_id=None):
    """
    Copy sharing records from one threat model to another.

    Args:
        source_job_id: The threat model whose roster is copied.
        target_job_id: The threat model receiving the roster.
        skip_user_id: A user to leave out, used to keep the target's own owner off its
            roster. A record naming the owner is rejected everywhere else, and it would
            make the model show up as both owned and shared.
    """
    try:
        sharing_table = dynamodb.Table(SHARING_TABLE)
        current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Query all sharing records for the source (with pagination)
        items = []
        query_params = {
            "KeyConditionExpression": "threat_model_id = :tm_id",
            "ExpressionAttributeValues": {":tm_id": source_job_id},
        }
        while True:
            response = sharing_table.query(**query_params)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_params["ExclusiveStartKey"] = last_key

        if skip_user_id:
            items = [item for item in items if item.get("user_id") != skip_user_id]

        with sharing_table.batch_writer() as batch:
            for item in items:
                new_item = copy.deepcopy(item)
                new_item["threat_model_id"] = target_job_id
                new_item["shared_at"] = current_time
                batch.put_item(Item=new_item)

        LOG.info(
            f"Copied {len(items)} sharing records from {source_job_id} to {target_job_id}"
        )
    except Exception as e:
        # Raise rather than log and continue. The caller asked for the roster to be
        # mirrored; reporting the version as created with an empty roster is a silent
        # lie, and it leaves the model inconsistent with what the user was told. This
        # runs before the agent is invoked, so failing here costs nothing but the retry.
        LOG.error(f"Failed to copy sharing records: {e}")
        raise


def _delete_sharing_records(job_id):
    """Delete all sharing records for a threat model."""
    try:
        sharing_table = dynamodb.Table(SHARING_TABLE)
        response = sharing_table.query(
            KeyConditionExpression="threat_model_id = :tm_id",
            ExpressionAttributeValues={":tm_id": job_id},
        )
        items = response.get("Items", [])
        if items:
            with sharing_table.batch_writer() as batch:
                for item in items:
                    batch.delete_item(
                        Key={
                            "threat_model_id": item["threat_model_id"],
                            "user_id": item["user_id"],
                        }
                    )
            LOG.info(f"Deleted {len(items)} sharing records for {job_id}")
    except Exception as e:
        LOG.error(f"Failed to delete sharing records: {e}")


@tracer.capture_method
def check_status(job_id):
    try:
        # Attempt to get the item from the DynamoDB table
        response = table.get_item(Key={"id": job_id})

        # Check if the item exists
        if "Item" in response:
            item = response["Item"]
            status = item.get("state", "Unknown")
            retry = item.get("retry", 0)
            detail = item.get("detail")
            session_id = item.get("session_id")
            execution_owner = item.get("execution_owner")

            result = {
                "id": job_id,
                "state": status,
                "retry": int(retry),
                "session_id": session_id,
            }

            # Only include detail if it exists
            if detail is not None:
                result["detail"] = detail

            # Include execution_owner if it exists
            if execution_owner is not None:
                result["execution_owner"] = execution_owner

            return result
        else:
            return {"id": job_id, "state": "Not Found"}

    except Exception as e:
        print(e)
        raise InternalError(e)


@tracer.capture_method
def check_trail(job_id):
    try:
        # Attempt to get the item from the DynamoDB table
        response = trail_table.get_item(Key={"id": job_id})

        # Check if the item exists
        if "Item" in response:
            # Assuming there's a 'status' field in your DynamoDB item
            assets = response["Item"].get("assets", "")
            flows = response["Item"].get("flows", "")
            gaps = response["Item"].get("gap", [])
            threats = response["Item"].get("threats", [])
            space_context = response["Item"].get("space_context", "")
            return {
                "id": job_id,
                "assets": assets,
                "flows": flows,
                "gaps": gaps,
                "threats": threats,
                "space_context": space_context,
            }
        else:
            return {"id": job_id}

    except Exception as e:
        print(e)
        raise InternalError(e)


@tracer.capture_method
def fetch_results(job_id, user_id=None):
    table = dynamodb.Table(AGENT_TABLE)

    try:
        response = table.get_item(Key={"job_id": job_id})

        if "Item" in response:
            item = convert_decimals(response["Item"])

            # Add access information if user_id is provided
            if user_id and user_id != "MCP":
                from services.collaboration_service import check_access
                from exceptions.exceptions import UnauthorizedError

                access_info = check_access(job_id, user_id)

                # Check if user has access
                if not access_info["has_access"]:
                    LOG.warning(
                        f"User {user_id} does not have access to threat model {job_id}"
                    )
                    raise UnauthorizedError(
                        "You do not have access to this threat model"
                    )

                # Add access information to response
                item["is_owner"] = access_info["is_owner"]
                item["access_level"] = access_info["access_level"]

            # Ensure last_modified_at exists for version tracking
            if "last_modified_at" not in item:
                # Set initial timestamp if not present
                current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
                item["last_modified_at"] = current_time

            return {
                "job_id": job_id,
                "state": "Found",
                "item": item,
            }
        else:
            return {"job_id": job_id, "state": "Not Found", "item": None}

    except UnauthorizedError:
        raise
    except Exception as e:
        LOG.error(e)
        raise InternalError(e)


@tracer.capture_method
def update_results(job_id, payload, owner, lock_token=None):
    table = dynamodb.Table(AGENT_TABLE)

    try:
        # For non-MCP users, check access and verify lock
        if owner != "MCP":
            from utils.authorization import require_access
            from services.lock_service import get_lock_status, lock_token_matches

            # Check if user has edit access (will raise UnauthorizedError if not)
            require_access(job_id, owner, required_level="EDIT")

            # Verify user holds valid lock (everyone including owner must have lock)
            lock_status = get_lock_status(job_id)

            if not lock_status.get("locked"):
                LOG.warning(f"No active lock for threat model {job_id}")
                raise UnauthorizedError("You must acquire a lock before editing")

            if lock_status.get("user_id") != owner:
                LOG.warning(
                    f"Lock for {job_id} held by {lock_status.get('user_id')}, not {owner}"
                )
                raise UnauthorizedError("Lock is held by another user")

            # Validate lock token if provided
            if lock_token and not lock_token_matches(job_id, lock_token):
                LOG.warning(f"Invalid lock token for threat model {job_id}")
                raise UnauthorizedError("Invalid lock token")

            # Get current server state for conflict detection and hash comparison
            current_item_response = table.get_item(Key={"job_id": job_id})
            current_item = None
            if "Item" in current_item_response:
                current_item = current_item_response["Item"]

            # Check for version conflict
            client_timestamp = payload.get("client_last_modified_at")
            if client_timestamp and current_item:
                server_timestamp = current_item.get("last_modified_at")

                # Compare timestamps - if server is newer, there's a conflict
                if server_timestamp and server_timestamp > client_timestamp:
                    LOG.warning(
                        f"Version conflict for {job_id}: server={server_timestamp}, client={client_timestamp}"
                    )
                    raise ConflictError(
                        {
                            "message": "The threat model has been modified by another user",
                            "server_timestamp": server_timestamp,
                            "client_timestamp": client_timestamp,
                            "server_state": convert_decimals(current_item),
                        }
                    )

            # Calculate content hash to detect actual changes
            new_content_hash = calculate_content_hash(payload)

            # Get previous content hash
            previous_content_hash = (
                current_item.get("content_hash") if current_item else None
            )

            # Only update timestamp and last_modified_by if content actually changed
            if new_content_hash != previous_content_hash:
                current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()
                payload["last_modified_by"] = owner
                payload["last_modified_at"] = current_time
                payload["content_hash"] = new_content_hash
                LOG.info(f"Content changed for {job_id}, updating timestamp")
            else:
                # Content hasn't changed, preserve existing timestamp
                if current_item:
                    payload["last_modified_at"] = current_item.get("last_modified_at")
                    payload["last_modified_by"] = current_item.get(
                        "last_modified_by", owner
                    )
                payload["content_hash"] = new_content_hash
                LOG.info(f"No content changes for {job_id}, preserving timestamp")

            # Remove client_last_modified_at from payload before saving
            payload.pop("client_last_modified_at", None)

        key = {"job_id": job_id}
        return update_dynamodb_item(table, key, payload, owner)

    except (UnauthorizedError, ConflictError):
        raise
    except Exception as e:
        LOG.error(e)
        raise


@tracer.capture_method
def restore(job_id, owner):
    agent_table = dynamodb.Table(AGENT_TABLE)
    state_table = dynamodb.Table(STATE)

    try:
        response = agent_table.get_item(Key={"job_id": job_id}, ConsistentRead=True)

        if "Item" not in response:
            LOG.warning(f"Item {job_id} not found")
            raise NotFoundError

        item = response["Item"]

        # Check if user has access (owner or EDIT permission)
        if owner != "MCP":
            from utils.authorization import require_access

            # This will raise UnauthorizedError if user doesn't have access
            # For restore, we need at least EDIT access
            require_access(job_id, owner, required_level="EDIT")

        backup_response = backup_table.get_item(Key={"job_id": job_id})
        if "Item" not in backup_response:
            LOG.warning(f"No backup found for job {job_id}")
            raise NotFoundError

        backup_data = backup_response["Item"]

        agent_table.put_item(Item=backup_data)

        # Clean up the backup after successful restore
        try:
            backup_table.delete_item(Key={"job_id": job_id})
        except Exception as e:
            LOG.warning(f"Failed to delete backup for {job_id}: {e}")

        current_time = datetime.datetime.now(datetime.timezone.utc).isoformat()

        state_response = state_table.get_item(Key={"id": job_id})
        if "Item" in state_response:
            retry = state_response["Item"].get("retry", 0)
        else:
            retry = 0

        # Use the actual owner from the item, not the requester
        actual_owner = item.get("owner")

        state_table.put_item(
            Item={
                "id": job_id,
                "owner": actual_owner,
                "retry": retry,
                "state": "COMPLETE",
                "cancelled": True,
                "updated_at": current_time,
            }
        )
        LOG.info(f"Restore completed for job {job_id} with cancelled flag set")

        return True
    except Exception as e:
        LOG.error(f"Failed to restore job {job_id}: {str(e)}")
        raise InternalError


def validate_pagination_params(limit, filter_mode):
    """
    Validate pagination parameters.

    Args:
        limit: Page size
        filter_mode: Filter mode

    Raises:
        ValueError: If parameters are invalid
    """
    # Validate page size
    valid_page_sizes = [10, 20, 50, 100]
    if limit not in valid_page_sizes:
        raise ValueError(f"Page size must be one of {valid_page_sizes}")

    # Validate filter mode
    valid_filters = ["owned", "shared", "all"]
    if filter_mode not in valid_filters:
        raise ValueError(f"Filter mode must be one of {valid_filters}")


def decode_cursor(cursor_str):
    """
    Decode and validate pagination cursor.

    Args:
        cursor_str: Base64-encoded JSON cursor string

    Returns:
        dict: Decoded cursor with 'owned', 'shared', and 'filter' keys

    Raises:
        ValueError: If cursor is invalid or malformed
    """
    if not cursor_str:
        return None

    try:
        # Decode base64
        decoded_bytes = base64.b64decode(cursor_str)
        cursor_data = json.loads(decoded_bytes.decode("utf-8"))

        # Validate cursor structure
        if not isinstance(cursor_data, dict):
            raise ValueError("Cursor must be a JSON object")

        # Extract keys (they may be None if that query is exhausted)
        owned_key = cursor_data.get("owned")
        shared_key = cursor_data.get("shared")
        filter_mode = cursor_data.get("filter", "all")

        return {"owned": owned_key, "shared": shared_key, "filter": filter_mode}
    except (base64.binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as e:
        LOG.warning(f"Invalid cursor format: {e}")
        raise ValueError("Invalid pagination cursor")


def encode_cursor(owned_key, shared_key, filter_mode):
    """
    Encode pagination state into a cursor string.

    Args:
        owned_key: DynamoDB LastEvaluatedKey for owned query (or None)
        shared_key: DynamoDB LastEvaluatedKey for shared query (or None)
        filter_mode: Current filter mode ('owned', 'shared', or 'all')

    Returns:
        str: Base64-encoded cursor, or None if both keys are None
    """
    # If both keys are None, there's no next page
    if owned_key is None and shared_key is None:
        return None

    cursor_data = {"owned": owned_key, "shared": shared_key, "filter": filter_mode}

    # Encode to JSON then base64
    cursor_json = json.dumps(cursor_data, default=str)
    cursor_bytes = cursor_json.encode("utf-8")
    cursor_b64 = base64.b64encode(cursor_bytes).decode("utf-8")

    return cursor_b64


def encode_single_cursor(last_evaluated_key: dict) -> str | None:
    """
    Encode a single DynamoDB LastEvaluatedKey into a base64 cursor string.

    Args:
        last_evaluated_key: DynamoDB LastEvaluatedKey dict

    Returns:
        Base64-encoded cursor string, or None if key is None/empty
    """
    if not last_evaluated_key:
        return None

    cursor_json = json.dumps(last_evaluated_key, default=str)
    cursor_bytes = cursor_json.encode("utf-8")
    return base64.b64encode(cursor_bytes).decode("utf-8")


# Fields to fetch from DynamoDB for catalog listing (avoids reading heavy fields)
_CATALOG_PROJECTION = "job_id, #owner, title, summary, #ts, s3_location, threat_list"
_CATALOG_PROJECTION_NAMES = {"#owner": "owner", "#ts": "timestamp"}


def _slim_catalog_item(item: dict) -> dict:
    """
    Return a lightweight copy of a threat model item for catalog listing.
    Keeps only the fields the UI needs and computes pre-aggregated stats
    from threat_list so the frontend doesn't need to iterate threats.
    """
    slim = {
        "job_id": item.get("job_id"),
        "owner": item.get("owner"),
        "title": item.get("title"),
        "summary": item.get("summary"),
        "timestamp": item.get("timestamp"),
        "s3_location": item.get("s3_location"),
        "is_owner": item.get("is_owner"),
        "access_level": item.get("access_level"),
        "shared_by": item.get("shared_by"),
    }

    # Compute likelihood counts server-side
    high = 0
    medium = 0
    low = 0
    threat_list = item.get("threat_list")
    if isinstance(threat_list, dict):
        threats = threat_list.get("threats")
        if isinstance(threats, list):
            for t in threats:
                if isinstance(t, dict):
                    likelihood = t.get("likelihood")
                    if likelihood == "High":
                        high += 1
                    elif likelihood == "Medium":
                        medium += 1
                    elif likelihood == "Low":
                        low += 1

    slim["stats"] = {
        "total": high + medium + low,
        "high": high,
        "medium": medium,
        "low": low,
    }

    return slim


def decode_single_cursor(cursor_str: str) -> dict | None:
    """
    Decode and validate a base64 cursor string back into a DynamoDB ExclusiveStartKey.

    Args:
        cursor_str: Base64-encoded JSON cursor string

    Returns:
        Decoded dict, or None if cursor_str is falsy

    Raises:
        ValueError: If cursor is invalid or malformed
    """
    if not cursor_str:
        return None

    try:
        decoded_bytes = base64.b64decode(cursor_str)
        cursor_data = json.loads(decoded_bytes.decode("utf-8"))

        if not isinstance(cursor_data, dict):
            raise ValueError("Cursor must be a JSON object")

        return cursor_data
    except (base64.binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as e:
        LOG.warning(f"Invalid single cursor format: {e}")
        raise ValueError("Invalid pagination cursor")


@tracer.capture_method
def fetch_owned_paginated(owner: str, limit: int, cursor: str = None) -> dict:
    """
    Fetch owned threat models with cursor-based pagination, sorted newest-first.

    Args:
        owner: User ID
        limit: Page size (must be one of 10, 20, 50, 100)
        cursor: Base64-encoded cursor string for next page (optional)

    Returns:
        dict with 'catalogs' and 'pagination' keys

    Raises:
        ValueError: If limit is invalid or cursor is malformed
    """
    valid_page_sizes = [10, 20, 50, 100]
    if limit not in valid_page_sizes:
        raise ValueError(f"Page size must be one of {valid_page_sizes}")

    state_table = dynamodb.Table(AGENT_TABLE)

    exclusive_start_key = decode_single_cursor(cursor) if cursor else None

    try:
        query_params = {
            "IndexName": "owner-timestamp-index",
            "KeyConditionExpression": "#owner = :owner_value",
            "ProjectionExpression": _CATALOG_PROJECTION,
            "ExpressionAttributeNames": {**_CATALOG_PROJECTION_NAMES},
            "ExpressionAttributeValues": {":owner_value": owner},
            "ScanIndexForward": False,
            "Limit": limit + 1,
        }

        if exclusive_start_key:
            query_params["ExclusiveStartKey"] = exclusive_start_key

        response = state_table.query(**query_params)

        items = response.get("Items", [])

        # Determine if there's a next page by checking if we got more than limit
        has_next_page = len(items) > limit
        if has_next_page:
            items = items[:limit]

        for item in items:
            item["is_owner"] = True
            item["access_level"] = "OWNER"

        slim_items = [_slim_catalog_item(item) for item in items]

        # Build cursor from the last item's key attributes if there's a next page
        next_cursor = None
        if has_next_page and items:
            last_item = items[-1]
            next_cursor = encode_single_cursor(
                {
                    "owner": last_item["owner"],
                    "job_id": last_item["job_id"],
                    "timestamp": last_item["timestamp"],
                }
            )

        return {
            "catalogs": convert_decimals(slim_items),
            "pagination": {
                "hasNextPage": has_next_page,
                "cursor": next_cursor,
                "totalReturned": len(items),
            },
        }
    except ValueError:
        raise
    except Exception as e:
        LOG.error(f"Error fetching owned paginated: {e}")
        raise InternalError(e)


@tracer.capture_method
def fetch_shared_paginated(user_id: str, limit: int, cursor: str = None) -> dict:
    """
    Fetch shared threat models with cursor-based pagination, sorted newest-first.

    Args:
        user_id: User ID
        limit: Page size (must be one of 10, 20, 50, 100)
        cursor: Base64-encoded cursor string for next page (optional)

    Returns:
        dict with 'catalogs' and 'pagination' keys

    Raises:
        ValueError: If limit is invalid or cursor is malformed
    """
    valid_page_sizes = [10, 20, 50, 100]
    if limit not in valid_page_sizes:
        raise ValueError(f"Page size must be one of {valid_page_sizes}")

    sharing_table = dynamodb.Table(SHARING_TABLE)

    exclusive_start_key = decode_single_cursor(cursor) if cursor else None

    try:
        query_params = {
            "IndexName": "user-timestamp-index",
            "KeyConditionExpression": "#user_id = :user_id",
            "ExpressionAttributeNames": {"#user_id": "user_id"},
            "ExpressionAttributeValues": {":user_id": user_id},
            "ScanIndexForward": False,
            "Limit": limit + 1,
        }

        if exclusive_start_key:
            query_params["ExclusiveStartKey"] = exclusive_start_key

        sharing_response = sharing_table.query(**query_params)

        sharing_records = sharing_response.get("Items", [])

        # Determine if there's a next page by checking if we got more than limit
        has_next_page = len(sharing_records) > limit
        if has_next_page:
            sharing_records = sharing_records[:limit]

        # Batch-fetch full threat model records from state table
        threat_model_ids = [r["threat_model_id"] for r in sharing_records]
        threat_models = _batch_fetch_threat_models(threat_model_ids)

        # Enrich records, skipping any where the threat model no longer exists
        items = []
        for sharing_record in sharing_records:
            tm_id = sharing_record["threat_model_id"]
            tm = threat_models.get(tm_id)
            if tm is None:
                continue
            # A sharing record naming the model's own owner is rejected on write now, but
            # records predating that rule would surface the user's own model here as
            # read-only, alongside the real entry under /owned.
            if tm.get("owner") == user_id:
                continue
            tm["is_owner"] = False
            tm["access_level"] = sharing_record["access_level"]
            tm["shared_by"] = sharing_record.get("shared_by")
            items.append(tm)

        slim_items = [_slim_catalog_item(item) for item in items]

        # Build cursor from the last sharing record's key attributes if there's a next page
        next_cursor = None
        if has_next_page and sharing_records:
            last_record = sharing_records[-1]
            next_cursor = encode_single_cursor(
                {
                    "threat_model_id": last_record["threat_model_id"],
                    "user_id": last_record["user_id"],
                    "shared_at": last_record["shared_at"],
                }
            )

        return {
            "catalogs": convert_decimals(slim_items),
            "pagination": {
                "hasNextPage": has_next_page,
                "cursor": next_cursor,
                "totalReturned": len(items),
            },
        }
    except ValueError:
        raise
    except Exception as e:
        LOG.error(f"Error fetching shared paginated: {e}")
        raise InternalError(e)


def query_owned_paginated(table, owner, limit, exclusive_start_key=None):
    """
    Query owned threat models with pagination.

    Args:
        table: DynamoDB table resource
        owner: User ID
        limit: Maximum number of items to return
        exclusive_start_key: DynamoDB key to start from (for pagination)

    Returns:
        dict: {
            'items': List of threat model items,
            'last_evaluated_key': DynamoDB key for next page (or None)
        }
    """
    try:
        query_params = {
            "IndexName": "owner-job-index",
            "KeyConditionExpression": "#owner = :owner_value",
            "ExpressionAttributeNames": {"#owner": "owner"},
            "ExpressionAttributeValues": {":owner_value": owner},
            "Limit": limit,
        }

        if exclusive_start_key:
            query_params["ExclusiveStartKey"] = exclusive_start_key

        response = table.query(**query_params)

        return {
            "items": response.get("Items", []),
            "last_evaluated_key": response.get("LastEvaluatedKey"),
        }
    except Exception as e:
        LOG.error(f"Error querying owned threat models: {e}")
        raise InternalError(e)


def query_shared_paginated(
    sharing_table, table, owner, limit, exclusive_start_key=None
):
    """
    Query shared threat models with pagination.

    Args:
        sharing_table: DynamoDB sharing table resource
        table: DynamoDB agent table resource
        owner: User ID
        limit: Maximum number of items to return
        exclusive_start_key: DynamoDB key to start from (for pagination)

    Returns:
        dict: {
            'items': List of threat model items with sharing info,
            'last_evaluated_key': DynamoDB key for next page (or None)
        }
    """
    try:
        query_params = {
            "IndexName": "user-index",
            "KeyConditionExpression": "#user_id = :user_id",
            "ExpressionAttributeNames": {"#user_id": "user_id"},
            "ExpressionAttributeValues": {":user_id": owner},
            "Limit": limit,
        }

        if exclusive_start_key:
            query_params["ExclusiveStartKey"] = exclusive_start_key

        sharing_response = sharing_table.query(**query_params)

        # Fetch full threat model details for each shared record
        shared_items = []
        for sharing_record in sharing_response.get("Items", []):
            threat_model_id = sharing_record["threat_model_id"]
            tm_response = table.get_item(Key={"job_id": threat_model_id})

            if "Item" in tm_response:
                item = tm_response["Item"]
                # Add access information
                item["is_owner"] = False
                item["access_level"] = sharing_record["access_level"]
                item["shared_by"] = sharing_record.get("shared_by")
                shared_items.append(item)

        return {
            "items": shared_items,
            "last_evaluated_key": sharing_response.get("LastEvaluatedKey"),
        }
    except Exception as e:
        LOG.error(f"Error querying shared threat models: {e}")
        raise InternalError(e)


def _get_all_shared(sharing_table, table, owner):
    """
    Query all shared threat models for a user (no pagination).

    Args:
        sharing_table: DynamoDB sharing table resource
        table: DynamoDB agent table resource
        owner: User ID

    Returns:
        list: List of threat model items with sharing info
    """
    try:
        query_params = {
            "IndexName": "user-index",
            "KeyConditionExpression": "#user_id = :user_id",
            "ExpressionAttributeNames": {"#user_id": "user_id"},
            "ExpressionAttributeValues": {":user_id": owner},
        }

        # Paginate through all sharing records
        all_sharing_records = []
        while True:
            sharing_response = sharing_table.query(**query_params)
            all_sharing_records.extend(sharing_response.get("Items", []))
            last_key = sharing_response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_params["ExclusiveStartKey"] = last_key

        # Fetch slim threat model details for each shared record
        shared_items = []
        for sharing_record in all_sharing_records:
            threat_model_id = sharing_record["threat_model_id"]
            tm_response = table.get_item(
                Key={"job_id": threat_model_id},
                ProjectionExpression=_CATALOG_PROJECTION,
                ExpressionAttributeNames=_CATALOG_PROJECTION_NAMES,
            )

            if "Item" in tm_response:
                item = tm_response["Item"]
                item["is_owner"] = False
                item["access_level"] = sharing_record["access_level"]
                item["shared_by"] = sharing_record.get("shared_by")
                shared_items.append(item)

        return shared_items
    except Exception as e:
        LOG.error(f"Error querying all shared threat models: {e}")
        raise InternalError(e)


@tracer.capture_method
def fetch_all(owner, limit=None, cursor=None, filter_mode="all"):
    """
    Fetch all threat models for a user (no pagination).

    Args:
        owner: User ID
        limit: Ignored (kept for API compatibility)
        cursor: Ignored (kept for API compatibility)
        filter_mode: Filter mode - "owned", "shared", or "all" (default: "all")

    Returns:
        dict: {
            "catalogs": [...],
            "pagination": {
                "hasNextPage": False,
                "cursor": None,
                "totalReturned": int
            }
        }
    """
    table = dynamodb.Table(AGENT_TABLE)
    sharing_table = dynamodb.Table(os.environ.get("SHARING_TABLE"))
    LOG.info(f"Fetching all items for owner: {owner}, filter: {filter_mode}")

    try:
        # Validate filter mode
        valid_filters = ["owned", "shared", "all"]
        if filter_mode not in valid_filters:
            raise ValueError(f"Filter mode must be one of {valid_filters}")

        owned_items = []
        shared_items = []

        # Query all owned threat models
        if filter_mode in ["owned", "all"]:
            owned_items = get_all_by_owner(table, owner)
            for item in owned_items:
                item["is_owner"] = True
                item["access_level"] = "OWNER"

        # Query all shared threat models
        if filter_mode in ["shared", "all"] and owner != "MCP":
            shared_result = _get_all_shared(sharing_table, table, owner)
            shared_items = shared_result

        # Combine and sort results by timestamp (newest first)
        all_items = owned_items + shared_items
        all_items.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

        return {
            "catalogs": convert_decimals(all_items),
            "pagination": {
                "hasNextPage": False,
                "cursor": None,
                "totalReturned": len(all_items),
            },
        }
    except ValueError:
        raise
    except Exception as e:
        LOG.error(e)
        raise


@tracer.capture_method
def delete_tm(job_id, owner, force_release=False):
    table = dynamodb.Table(AGENT_TABLE)
    sharing_table = dynamodb.Table(os.environ.get("SHARING_TABLE"))

    try:
        # For non-MCP users, check if user is owner
        if owner != "MCP":
            from utils.authorization import require_owner
            from services.lock_service import (
                get_lock_status,
                force_release_lock as force_lock_release,
            )

            # Verify user is owner
            require_owner(job_id, owner)

            # Check for active locks
            lock_status = get_lock_status(job_id)

            if lock_status.get("locked"):
                lock_holder = lock_status.get("user_id")

                # If lock is held by someone else and force_release is not requested
                if lock_holder != owner and not force_release:
                    LOG.warning(f"Cannot delete {job_id} - locked by {lock_holder}")
                    raise ConflictError(
                        f"Cannot delete threat model while it is locked by {lock_holder}. "
                        "Use force_release=true to override."
                    )

                # Force release the lock if requested
                if lock_holder != owner:
                    LOG.info(f"Force releasing lock for {job_id} before deletion")
                    force_lock_release(job_id, owner)

        # Check if there's an active execution and stop it
        status = check_status(job_id)
        if status.get("state") not in ["COMPLETE", "FAILED", "Not Found"]:
            # There's an active execution, try to stop it
            session_id = status.get("session_id")
            if session_id:
                try:
                    LOG.info(f"Stopping active execution for {job_id} before deletion")
                    # Use override_execution_owner=True to allow owner to stop executions started by others
                    delete_session(
                        job_id, session_id, owner, override_execution_owner=True
                    )
                except Exception as e:
                    LOG.warning(f"Failed to stop execution for {job_id}: {e}")
                    # Continue with deletion even if stop fails

        # Delete associated attack trees before deleting threat model
        try:
            from services.attack_tree_service import (
                delete_attack_trees_for_threat_model,
            )

            LOG.info(f"Deleting attack trees for threat model {job_id}")
            delete_attack_trees_for_threat_model(job_id, owner)
        except Exception as e:
            LOG.warning(f"Error deleting attack trees for {job_id}: {e}")
            # Continue with threat model deletion even if attack tree deletion fails

        key = {"job_id": job_id}
        item = fetch_results(job_id).get("item")
        object_key = item.get("s3_location")
        s3_locations = item.get("s3_locations")
        if not object_key:
            LOG.info(f"Object key not found for job_id: {job_id}")
            raise InternalError()

        # Delete from DynamoDB
        delete_dynamodb_item(table, key, owner)

        # Delete backup if it exists
        try:
            backup_table.delete_item(Key={"job_id": job_id})
        except Exception as e:
            LOG.warning(f"Error deleting backup for {job_id}: {e}")

        # Delete all S3 objects (multi-file support)
        deleted_keys = set()
        if s3_locations:
            for loc in s3_locations:
                if loc and loc not in deleted_keys:
                    delete_s3_object(loc)
                    deleted_keys.add(loc)
        # Always delete primary s3_location (handles old records without s3_locations)
        if object_key and object_key not in deleted_keys:
            delete_s3_object(object_key)

        # Clean up sharing records if any exist
        if owner != "MCP":
            try:
                # Query all sharing records for this threat model
                sharing_response = sharing_table.query(
                    KeyConditionExpression="threat_model_id = :tm_id",
                    ExpressionAttributeValues={":tm_id": job_id},
                )

                # Delete all sharing records
                with sharing_table.batch_writer() as batch:
                    for item in sharing_response.get("Items", []):
                        batch.delete_item(
                            Key={
                                "threat_model_id": item["threat_model_id"],
                                "user_id": item["user_id"],
                            }
                        )

                LOG.info(
                    f"Deleted {len(sharing_response.get('Items', []))} sharing records for {job_id}"
                )
            except Exception as e:
                LOG.warning(f"Error cleaning up sharing records: {e}")
                # Continue with deletion even if sharing cleanup fails

        return {"job_id": job_id, "state": "Deleted"}
    except UnauthorizedError:
        raise
    except Exception as e:
        LOG.error(e)
        raise


@tracer.capture_method
def delete_session(job_id, session_id, owner, override_execution_owner=False):
    agent_table = dynamodb.Table(AGENT_TABLE)
    state_table = dynamodb.Table(STATE)

    try:
        # Security validation: query STATE table and verify ownership
        state_response = state_table.get_item(Key={"id": job_id})

        if "Item" not in state_response:
            LOG.warning(f"Job {job_id} not found")
            raise NotFoundError

        state_item = state_response["Item"]

        # Verify session_id and id (job_id) match
        if state_item.get("session_id") != session_id or state_item.get("id") != job_id:
            LOG.warning(f"Session validation failed for job {job_id}")
            raise NotFoundError

        # When override_execution_owner is True (called from delete_tm), verify threat model ownership instead
        if override_execution_owner:
            # Verify the caller is the threat model owner
            tm_owner = state_item.get("owner")
            if tm_owner != owner:
                LOG.warning(
                    f"Authorization failed: {owner} is not the owner of threat model {job_id}"
                )
                raise UnauthorizedError(
                    "You do not have permission to stop this threat modeling session. Only the threat model owner can stop it during deletion."
                )
            LOG.info(
                f"Override enabled: {owner} (threat model owner) stopping execution started by {state_item.get('execution_owner')}"
            )
        else:
            # Normal flow: verify execution_owner matches (only the user who started the execution can stop it)
            execution_owner = state_item.get("execution_owner", state_item.get("owner"))
            if execution_owner != owner:
                LOG.warning(
                    f"Authorization failed: {owner} did not initiate execution of job {job_id}, {execution_owner} did"
                )
                raise UnauthorizedError(
                    "You do not have permission to stop this threat modeling session. Only the user who started the execution can stop it."
                )

        try:
            response = agent_core_client.stop_runtime_session(
                runtimeSessionId=session_id, agentRuntimeArn=AGENT_CORE_RUNTIME
            )
            LOG.info(
                f"Session {session_id} stopped successfully with response code: {response['statusCode']}"
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ResourceNotFoundException":
                LOG.warning(f"Session {session_id} not found, proceeding with cleanup")
            else:
                raise

        key = {"job_id": job_id}
        item = fetch_results(job_id).get("item")
        object_key = item.get("s3_location")

        has_backup = "Item" in backup_table.get_item(Key={"job_id": job_id})

        if not has_backup:
            if not object_key:
                LOG.info(f"Object key not found for job_id: {job_id}")
                raise InternalError()
            delete_dynamodb_item(agent_table, key, owner)
            delete_s3_object(object_key)
            # Also delete sharing records if this was a version job
            parent_id = state_item.get("parent_id")
            if parent_id:
                _delete_sharing_records(job_id)
            # Also delete from state table
            state_table.delete_item(Key={"id": job_id})
            LOG.info(f"State table item deleted for job_id: {job_id}")
            result = {"job_id": job_id, "state": "Deleted"}
            if parent_id:
                result["parent_id"] = parent_id
            return result
        restore(job_id, owner)
        return {"job_id": job_id, "state": "Restored"}
    except Exception as e:
        LOG.error(e)
        raise


@tracer.capture_method
def generate_presigned_url(owner, file_type="image/png", expiration=300):
    # The owner prefix is what invoke_lambda checks to confirm the caller uploaded
    # the key they submit. See _validate_upload_keys.
    key = f"{_upload_key_prefix(owner)}{uuid.uuid4()}"
    try:
        response = s3_pre.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": ARCHITECTURE_BUCKET,
                "Key": key,
                "ContentType": file_type,
            },
            ExpiresIn=expiration,
            HttpMethod="PUT",
        )
    except Exception as e:
        LOG.error(e)
        raise InternalError(e)

    return {"presigned": response, "name": key}


def extract_threat_model_id_from_s3_location(s3_location: str) -> str:
    """
    Extract threat model ID from S3 location.

    NOTE: This function currently assumes s3_location IS the threat model ID,
    which is INCORRECT. The s3_location is a separate UUID for the S3 object.

    TODO: This needs to be refactored to accept threat_model_id directly
    instead of s3_location. The API should be changed to:
    - Accept threat_model_id as input
    - Look up the threat model record to get s3_location
    - Generate presigned URL for that s3_location

    This would be more efficient (direct get vs scan) and more logical.

    Args:
        s3_location: The S3 key/path (currently incorrectly assumed to be UUID)

    Returns:
        str: The threat model ID (UUID)

    Raises:
        ValueError: If s3_location is empty or not a valid UUID format
        NotFoundError: If the ID cannot be extracted
    """
    if not s3_location or not s3_location.strip():
        raise ValueError("S3 location cannot be empty")

    # S3 location is the UUID itself (INCORRECT ASSUMPTION)
    threat_model_id = s3_location.strip()

    # Validate UUID format
    try:
        uuid.UUID(threat_model_id)
    except (ValueError, AttributeError):
        LOG.warning(f"Invalid UUID format for S3 location: {s3_location}")
        raise NotFoundError(f"Invalid threat model ID format: {s3_location}")

    return threat_model_id


@tracer.capture_method
def generate_presigned_download_url(threat_model_id, user_id=None, expiration=300):
    """
    Generate a presigned URL for downloading a threat model's architecture diagram from S3.

    Args:
        threat_model_id (str): The threat model ID (job_id)
        user_id (str, optional): User ID requesting the presigned URL. If provided, authorization is checked.
        expiration (int, optional): Time in seconds until the presigned URL expires. Defaults to 300.

    Returns:
        str: Presigned URL that can be used to download the object

    Raises:
        UnauthorizedError: If user doesn't have access to the threat model
        NotFoundError: If threat model not found or has no s3_location
        InternalError: If there is an error generating the presigned URL
    """
    # If user_id is provided, check authorization
    if user_id:
        from utils.authorization import require_access

        # Verify user has at least READ_ONLY access
        require_access(threat_model_id, user_id, required_level="READ_ONLY")

    # Look up the threat model to get the s3_location
    try:
        agent_table = dynamodb.Table(AGENT_TABLE)
        response = agent_table.get_item(Key={"job_id": threat_model_id})

        if "Item" not in response:
            raise NotFoundError(f"Threat model {threat_model_id} not found")

        s3_location = response["Item"].get("s3_location")
        if not s3_location:
            raise NotFoundError(
                f"Threat model {threat_model_id} has no architecture diagram"
            )

    except NotFoundError:
        raise
    except Exception as e:
        LOG.error(f"Error fetching threat model {threat_model_id}: {e}")
        raise InternalError(f"Failed to fetch threat model: {str(e)}")

    # Generate presigned URL for the S3 object
    try:
        response = s3_pre.generate_presigned_url(
            "get_object",
            Params={"Bucket": ARCHITECTURE_BUCKET, "Key": s3_location},
            ExpiresIn=expiration,
            HttpMethod="GET",
        )
    except Exception as e:
        LOG.error(e)
        raise InternalError(e)

    return response


def _batch_fetch_threat_models(threat_model_ids: list) -> dict:
    """
    Batch fetch threat models from DynamoDB.

    Args:
        threat_model_ids: List of threat model IDs to fetch

    Returns:
        Dict mapping threat_model_id -> threat model item
    """
    if not threat_model_ids:
        return {}

    try:
        # DynamoDB batch_get_item supports up to 100 items per request
        # Split into chunks if needed
        chunk_size = 100
        all_items = {}

        for i in range(0, len(threat_model_ids), chunk_size):
            chunk = threat_model_ids[i : i + chunk_size]

            response = dynamodb.batch_get_item(
                RequestItems={
                    AGENT_TABLE: {
                        "Keys": [{"job_id": tm_id} for tm_id in chunk],
                        "ProjectionExpression": _CATALOG_PROJECTION,
                        "ExpressionAttributeNames": _CATALOG_PROJECTION_NAMES,
                    }
                }
            )

            # Map items by job_id
            for item in response.get("Responses", {}).get(AGENT_TABLE, []):
                all_items[item["job_id"]] = item

            # Handle unprocessed keys (throttling)
            unprocessed = response.get("UnprocessedKeys", {})
            if unprocessed:
                LOG.warning(
                    f"Unprocessed keys in batch_get_item: {len(unprocessed)} items"
                )

        return all_items
    except Exception as e:
        LOG.error(f"Error batch fetching threat models: {e}")
        return {}


def _batch_fetch_sharing_records(threat_model_ids: list, user_id: str) -> dict:
    """
    Batch fetch sharing records from DynamoDB.

    Args:
        threat_model_ids: List of threat model IDs
        user_id: User ID to check sharing for

    Returns:
        Dict mapping threat_model_id -> sharing record (if exists)
    """
    if not threat_model_ids:
        return {}

    try:
        # DynamoDB batch_get_item supports up to 100 items per request
        chunk_size = 100
        all_items = {}

        for i in range(0, len(threat_model_ids), chunk_size):
            chunk = threat_model_ids[i : i + chunk_size]

            response = dynamodb.batch_get_item(
                RequestItems={
                    SHARING_TABLE: {
                        "Keys": [
                            {"threat_model_id": tm_id, "user_id": user_id}
                            for tm_id in chunk
                        ]
                    }
                }
            )

            # Map items by threat_model_id
            for item in response.get("Responses", {}).get(SHARING_TABLE, []):
                all_items[item["threat_model_id"]] = item

        return all_items
    except Exception as e:
        LOG.error(f"Error batch fetching sharing records: {e}")
        return {}


def _check_access_cached(
    threat_model_id: str, user_id: str, threat_models_cache: dict, sharing_cache: dict
) -> dict:
    """
    Check access using pre-fetched cache data.

    Args:
        threat_model_id: Threat model ID to check
        user_id: User ID requesting access
        threat_models_cache: Pre-fetched threat models
        sharing_cache: Pre-fetched sharing records

    Returns:
        Dict with {has_access: bool, access_level: str, is_owner: bool}

    Raises:
        NotFoundError: If threat model not found
    """
    # Check if threat model exists in cache
    if threat_model_id not in threat_models_cache:
        raise NotFoundError(f"Threat model {threat_model_id} not found")

    item = threat_models_cache[threat_model_id]
    owner = item.get("owner")

    # Check if user is the owner
    if owner == user_id:
        return {"has_access": True, "is_owner": True, "access_level": "OWNER"}

    # Check if user is a collaborator (from cache)
    if threat_model_id in sharing_cache:
        return {
            "has_access": True,
            "is_owner": False,
            "access_level": sharing_cache[threat_model_id].get("access_level"),
        }

    # No access
    return {"has_access": False, "is_owner": False, "access_level": None}


def generate_presigned_download_url_with_auth(
    threat_model_id: str, user_id: str, expiration: int = 300
) -> str:
    """
    Generate presigned URL with authorization check.

    This function always performs authorization checks before generating
    the presigned URL. It verifies the user has at least READ_ONLY access
    to the threat model.

    Args:
        threat_model_id: The threat model ID (job_id)
        user_id: User requesting access
        expiration: URL expiration time in seconds (default: 300)

    Returns:
        str: Presigned URL for downloading the architecture diagram

    Raises:
        UnauthorizedError: If user lacks access to the threat model
        NotFoundError: If threat model not found
        InternalError: If presigned URL generation fails
    """
    # Generate presigned URL with authorization
    # The generate_presigned_download_url function will handle both authorization and S3 lookup
    return generate_presigned_download_url(
        threat_model_id, user_id=user_id, expiration=expiration
    )


def generate_presigned_download_urls_batch(
    threat_model_ids: list, user_id: str, expiration: int = 300
) -> list:
    """
    Generate multiple presigned URLs with authorization checks.

    Optimized to use batch DynamoDB reads for better performance.
    Processes requests in parallel for performance. Each threat model is
    processed independently - authorization failures for one threat model do not
    prevent processing of other threat models.

    Args:
        threat_model_ids: List of threat model IDs (job_ids)
        user_id: User requesting access
        expiration: URL expiration time in seconds (default: 300)

    Returns:
        List of dicts with structure:
        {
            "threat_model_id": str,
            "presigned_url": str (if successful),
            "error": str (if failed),
            "success": bool
        }

    Note:
        Results are returned in the same order as input threat_model_ids.
        Partial failures are supported - some items may succeed while others fail.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    # Batch fetch all threat models and sharing records upfront
    threat_models_cache = _batch_fetch_threat_models(threat_model_ids)
    sharing_cache = _batch_fetch_sharing_records(threat_model_ids, user_id)

    def process_single_threat_model(threat_model_id: str, index: int) -> dict:
        """
        Process a single threat model and return result with index for ordering.
        Uses cached data for authorization and threat model lookup.

        Args:
            threat_model_id: Threat model ID to process
            index: Original index in input list for maintaining order

        Returns:
            dict: Result with index for ordering
        """
        try:
            # Check authorization using cached data
            access_info = _check_access_cached(
                threat_model_id, user_id, threat_models_cache, sharing_cache
            )

            if not access_info["has_access"]:
                raise UnauthorizedError("You do not have access to this threat model")

            # Get s3_location from cached threat model
            if threat_model_id not in threat_models_cache:
                raise NotFoundError(f"Threat model {threat_model_id} not found")

            s3_location = threat_models_cache[threat_model_id].get("s3_location")
            if not s3_location:
                raise NotFoundError(
                    f"Threat model {threat_model_id} has no architecture diagram"
                )

            # Generate presigned URL (fast, no I/O)
            presigned_url = s3_pre.generate_presigned_url(
                "get_object",
                Params={"Bucket": ARCHITECTURE_BUCKET, "Key": s3_location},
                ExpiresIn=expiration,
                HttpMethod="GET",
            )

            return {
                "index": index,
                "threat_model_id": threat_model_id,
                "presigned_url": presigned_url,
                "success": True,
            }
        except UnauthorizedError as e:
            LOG.warning(f"Authorization failed for {threat_model_id}: {e}")
            return {
                "index": index,
                "threat_model_id": threat_model_id,
                "error": f"Unauthorized: {str(e)}",
                "success": False,
            }
        except NotFoundError as e:
            LOG.warning(f"Not found error for {threat_model_id}: {e}")
            return {
                "index": index,
                "threat_model_id": threat_model_id,
                "error": f"Not Found: {str(e)}",
                "success": False,
            }
        except ValueError as e:
            LOG.warning(f"Validation error for {threat_model_id}: {e}")
            return {
                "index": index,
                "threat_model_id": threat_model_id,
                "error": f"Invalid: {str(e)}",
                "success": False,
            }
        except Exception as e:
            LOG.error(f"Unexpected error processing {threat_model_id}: {e}")
            return {
                "index": index,
                "threat_model_id": threat_model_id,
                "error": f"Internal Error: {str(e)}",
                "success": False,
            }

    # Process all threat models in parallel
    results_with_index = []
    with ThreadPoolExecutor(max_workers=10) as executor:
        # Submit all tasks with their original index
        future_to_index = {
            executor.submit(process_single_threat_model, tm_id, idx): idx
            for idx, tm_id in enumerate(threat_model_ids)
        }

        # Collect results as they complete
        for future in as_completed(future_to_index):
            try:
                result = future.result()
                results_with_index.append(result)
            except Exception as e:
                # This should not happen as exceptions are caught in process_single_threat_model
                idx = future_to_index[future]
                LOG.error(f"Unexpected error in future for index {idx}: {e}")
                results_with_index.append(
                    {
                        "index": idx,
                        "threat_model_id": threat_model_ids[idx],
                        "error": f"Internal Error: {str(e)}",
                        "success": False,
                    }
                )

    # Sort results by original index to maintain input order
    results_with_index.sort(key=lambda x: x["index"])

    # Remove index from results before returning
    results = []
    for result in results_with_index:
        result_copy = result.copy()
        del result_copy["index"]
        results.append(result_copy)

    return results
