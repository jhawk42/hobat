import os
import subprocess
import re
import json
import logging
import time

# Container use flag default value (1 means use container, 0 means do not use container)
TD_OTBR_CONTAINER_USE_DEFAULT = 1
# Environment variable name to determine if default container name should be used
TD_OTBR_CONTAINER_USE_ENV = "TD_OTBR_CONTAINER_USE"

# Default container name for OTBR Docker image
TD_OTBR_CONTAINER_NAME_HAOS_ADDON = "app_core_openthread_border_router"
TD_OTBR_CONTAINER_NAME_DEFAULT = "otbr"
TD_OTBR_CONTAINER_NAME_ENV = (
    "TD_OTBR_CONTAINER_NAME"  # Environment variable name for OTBR container name
)
TD_OT_CTL_TIMEOUT_ENV = (
    "TD_OT_CTL_TIMEOUT"  # Environment variable name for ot-ctl subprocess timeout
)
TD_OT_CTL_TIMEOUT_DEFAULT = 30  # Default subprocess timeout in seconds


def exec_ot_ctl_dispatch(cmd, container_name=None):
    """
    Executes an ot-ctl command inside a running OTBR Docker container.
    """

    # Construct the docker exec command
    # -i flag keeps STDIN open, preventing premature termination for large outputs
    docker_cmd = [
        "docker",
        "exec",
        "-i",
        container_name,
        "sh",
        "-c",
        f"ot-ctl {cmd}",
    ]

    # command line option support to run ot-ctl command without docker exec
    local_cmd = ["sh", "-c", f"ot-ctl {cmd}"]

    if container_name is not None:
        # Use the docker command for now, but this can be extended to support non-docker execution
        # in the future
        command = docker_cmd
    else:
        command = local_cmd

    from otbr_restapi_util import redact_sensitive_text
    from td_logging import format_event

    # Log the command being executed without inline dataset credentials.
    logging.debug("[DEBUG] %s", redact_sensitive_text(str(command)))

    started_at = time.monotonic()
    state = "raised"
    exit_code = None
    stdout = None
    stderr = None
    stdin_fds = ()
    try:
        # Run the command and capture output
        timeout_sec = int(os.environ.get(
            TD_OT_CTL_TIMEOUT_ENV, TD_OT_CTL_TIMEOUT_DEFAULT))
        run_kwargs = {}
        if container_name is not None:
            # Hold docker-exec stdin open: socket proxies such as socat drop
            # output after 0.5s of silence once stdin reaches EOF.
            stdin_fds = os.pipe()
            run_kwargs["stdin"] = stdin_fds[0]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout_sec,
            **run_kwargs,
        )
        stdout, stderr = result.stdout, result.stderr
        exit_code = result.returncode
        output = stdout.strip()
        state = "returned"
        return output
    except subprocess.TimeoutExpired as exc:
        state = "timeout"
        stdout, stderr = exc.output, exc.stderr
        logging.error(
            "[ERROR] ot-ctl command timed out after %ss: %s",
            timeout_sec, redact_sensitive_text(str(command)),
        )
        return f"Error: command timed out after {timeout_sec}s"
    except subprocess.CalledProcessError as e:
        state = "failed"
        exit_code = e.returncode
        stdout, stderr = e.output, e.stderr
        err_str = e.stderr.strip() if e.stderr else "Unknown error"
        safe_err_str = redact_sensitive_text(err_str)
        safe_output = redact_sensitive_text(e.output.strip()) if e.output else "No output"

        # log return code and output for debugging
        logging.error(
            "[ERROR] ot-ctl command failed: Return code: %s Error: %s",
            e.returncode,
            safe_err_str,
        )
        logging.error("[ERROR] Command: %s", redact_sensitive_text(str(command)))

        logging.error("[ERROR] Output: %s", safe_output)

        return f"Error: {safe_err_str}"
    finally:
        for fd in stdin_fds:
            os.close(fd)
        sizes = {
            f"{name}_bytes": (
                None if value is None
                else len(value.encode("utf-8") if isinstance(value, str) else value)
            )
            for name, value in (("stdout", stdout), ("stderr", stderr))
        }
        stdout_empty = None if stdout is None else not stdout.strip()
        # Non-interactive ot-ctl exits cleanly only after Done/Error or a closed session.
        terminated = None
        if state == "returned" and isinstance(stdout, str):
            lines = stdout.strip().splitlines()
            terminated = bool(lines) and (
                lines[-1].strip() == "Done" or lines[-1].startswith("Error ")
            )
        stderr_text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
        level = (
            logging.ERROR if state != "returned"
            else logging.WARNING if stderr or stdout_empty or terminated is False
            else logging.INFO
        )
        logging.log(
            level, "%s",
            format_event(
                "transport_end", source="otbr-cli", command="ot-ctl",
                stage="transport",
                mode="docker" if container_name is not None else "local",
                state=state, exit=exit_code,
                elapsed_s=max(0.0, time.monotonic() - started_at),
                **sizes,
                stdout_empty=stdout_empty,
                terminated=terminated,
                stderr_present=None if stderr is None else bool(stderr),
                stderr=stderr_text,
            ),
        )


def exec_ot_ctl(command, container_name=TD_OTBR_CONTAINER_NAME_DEFAULT):
    """
    Wrapper to execute ot-ctl command and return output.
    Inject docker container name and run ot-ctl command

    Keeps the container name management in one place and easily switch between
    docker and non-docker execution in the future.

    Note:  Default container name "otbr" used by the OpenThread Border Router (OTBR)
           Docker image. This can be overridden by setting the TD_OTBR_CONTAINER_NAME environment variable.
    """

    # get container name from environment variable or use default
    env_container_name = os.getenv(TD_OTBR_CONTAINER_NAME_ENV)
    if env_container_name:
        container_name = env_container_name

    # get container use flag from environment variable or use default
    env_container_use = os.getenv(TD_OTBR_CONTAINER_USE_ENV)
    if env_container_use is not None:
        container_use = int(env_container_use)
    else:
        container_use = TD_OTBR_CONTAINER_USE_DEFAULT

    # if container use flag is set to 0, do not use a container name (i.e. run ot-ctl command without docker exec)
    if container_use == 0:
        container_name = None

    # use the provided container name or default if not provided
    output = exec_ot_ctl_dispatch(command, container_name)
    return output
