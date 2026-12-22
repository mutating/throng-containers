# throng-containers

A [throng](https://github.com/mutating/throng) plugin that executes commands inside temporary Docker containers on your computer.

The plugin gives every isolate its own throwaway container: your files are copied into the container's working directory, commands run there as ordinary bash commands, and everything the container produced can be read back as the isolate's state. When the isolate is destroyed, the container is removed together with everything inside it.

## Table of Contents

- [**Installation**](#installation)
- [**Quick start**](#quick-start)
- [**How it works**](#how-it-works)
- [**Configuration**](#configuration)
- [**Isolate pools**](#isolate-pools)
- [**Cancellation**](#cancellation)
- [**Installing packages and preparation**](#installing-packages-and-preparation)
- [**Errors**](#errors)
- [**Requirements and limitations**](#requirements-and-limitations)
- [**Development**](#development)

## Installation

```bash
pip install throng-containers
```

The plugin talks to the Docker daemon through the [Docker SDK for Python](https://docker-py.readthedocs.io/), so a working Docker environment is required: Docker Desktop, Colima, OrbStack, a native Linux daemon, Podman (through its Docker-compatible API socket), or any other daemon reachable through `DOCKER_HOST`.

## Quick start

The plugin registers itself under the name `containers`, so it is used like any other throng plugin:

```python
>>> from throng import throng
>>> manager = throng('.')['containers']
>>> result = manager.run('echo hello-from-container')
>>> print(result.stdout)
hello-from-container
```

`manager.run()` creates a fresh container, copies the files of the current directory into it, executes the command, and removes the container before returning. The whole life cycle of the container is confined to a single call, which makes this the simplest, but also the most expensive, way to use the plugin.

For several commands on the same set of files, open an isolate explicitly. The container lives for the duration of the context manager:

```python
>>> with throng('.')['containers'].scope() as isolate:
...     isolate.run('echo build > build.log')
...     isolate.run('cat build.log')
...
ContainersResult(...)  # build.log contents are visible to both commands
```

Any file the commands create or modify becomes part of the isolate's state and can be retrieved with `isolate.read()`, which returns the working directory as a TAR archive of bytes — the same format throng uses for state:

```python
>>> with throng('.')['containers'].scope() as isolate:
...     isolate.run('echo changed > file.txt')
...     state = isolate.read()
```

The state can later be fed to a new isolate, for example through `scope(state=...)` or `manager.run(..., state=...)`, to continue the work where it was interrupted.

## How it works

1. The manager reads the source directory into a TAR archive (state). Exclusions configured for the manager are applied at this step.
2. Creating an isolate starts a container from the configured image with a keep-alive command (`sleep infinity`) and its working directory set to `/work`.
3. The state archive is extracted into `/work` inside the container.
4. Every `run()` call executes the command with `bash -c` inside the container's working directory. Standard output and standard error are captured separately, and the command's exit code becomes the result's return code.
5. `read()` packs the container's `/work` back into a TAR archive, applying the same exclusions.
6. Destroying the isolate removes the container with all of its changes.

Because each command runs through bash, the full power of the shell is available: pipes, redirections, loops, globs, and so on.

## Configuration

The plugin is configured through [skelet](https://github.com/mutating/skelet) sources. The following settings are understood:

| Field    | Default    | Description                                                                                   |
|----------|------------|-----------------------------------------------------------------------------------------------|
| `image`  | `ubuntu`   | The Docker image used for isolates. Pulled automatically when missing.                         |
| `python` | `python3`  | The Python interpreter inside the container, used by the `packages` mechanism.                 |

Settings are resolved from (the first source that provides a value wins):

1. Values passed to the class directly: `ConteinersConfig(image='alpine')`.
2. Environment variables: `THRONG_CONTAINERS_IMAGE`, `THRONG_CONTAINERS_PYTHON`.
3. Configuration files: `throng_containers.toml`, `.throng_containers.toml`, the `[tool.throng_containers]` table of `pyproject.toml`, `throng_containers.yaml`, `.throng_containers.yaml`, `throng_containers.json`, `.throng_containers.json`.

```bash
export THRONG_CONTAINERS_IMAGE=python:3.12-slim
```

```toml
[tool.throng_containers]
image = 'python:3.12-slim'
python = 'python'
```

The configuration is read when a manager is created, so changing the environment or files between plugin calls affects subsequent calls.

## Isolate pools

Containers are expensive to create, so throng's isolate pools are the recommended way to run many commands: a fixed number of containers is kept alive, and tasks are distributed between them.

```python
>>> manager = throng('.')['containers']
>>> with manager.pool(size=4, reuse=True) as pool:
...     futures = [pool.run(f'echo job-{index}') for index in range(8)]
...     for future in futures:
...         print(future.wait()[0].stdout)
job-0
job-1
...
```

With `reuse=True`, each pool worker keeps its container between tasks; with `reuse=False`, every task gets a brand-new container. The pool machinery (retries, fast exits, task queues) is provided by throng itself and works with this plugin like with any other.

## Cancellation

Commands accept a [cantok](https://github.com/mutating/cantok) cancellation token. When the token is cancelled, the command's process group is killed with `SIGKILL`, the result is returned with `success=False` and `killed_by_token=True`, and the isolate stays alive and usable for further commands:

```python
>>> from cantok import TimeoutToken
>>> manager.run('sleep 100', token=TimeoutToken(5))
ContainersResult(success=False, returncode=137, stdout='', stderr='', killed_by_token=True)
```

Killing the whole process group means that orphaned children spawned by the command are removed as well, so they cannot keep the command's output stream open. A command that has already finished normally is reported with its real exit code even if the token is cancelled a moment later.

## Installing packages and preparation

The `packages` argument of the plugin installs Python packages into every created isolate before the first command runs:

```python
>>> manager = throng('.', packages=['requests'])['containers']
```

Installation is performed with `<python> -m pip install` inside the container, so the configured image must actually contain the configured interpreter. The default `ubuntu` image does not include Python; use an image such as `python:3.12-slim`, or install Python first through `prepare`.

The `prepare` argument runs a series of commands inside the isolate before the first command of every task:

```python
>>> manager = throng('.', prepare=['apt-get update', 'apt-get install -y git'])['containers']
```

A failing preparation command or package installation raises `PreparationCommandFailedError` or `InterruptedInstallationError` and destroys the isolate.

## Errors

Plugin-specific errors are defined in `throng_containers.errors` and are compatible with throng's common exception boundary (`ThrongError`):

- `ContainersError` — the base error of the plugin.
- `ContainerIsolateDestroyedError` — raised when a command is requested from an isolate that has already been destroyed.

Ordinary Docker failures (a missing image that cannot be pulled, an unreachable daemon, and the like) are surfaced as the Docker SDK's own exceptions, such as `docker.errors.DockerException` and `docker.errors.ImageNotFound`.

## Requirements and limitations

- A running container engine that speaks the Docker Engine API: Docker, Colima, OrbStack, Podman (its API service exposes a Docker-compatible socket), or a remote daemon. Point the plugin at the engine with the standard `DOCKER_HOST` variable, or let it follow the current Docker CLI context.
- The configured image must contain `bash` (commands are executed with `bash -c`) and `sleep` (used for the keep-alive process). The default `ubuntu` image satisfies both requirements.
- The `packages` mechanism additionally requires the configured Python interpreter inside the image.
- Containers are removed when isolates are destroyed, but a hard crash of the Python process (for example `kill -9`) can leave containers behind; `docker container prune` cleans them up.
- Cancellation kills the command's process group; a process that re-creates its own session (`setsid`) or changes its process group is not killed.
- The plugin does not build images and does not manage registries; it only runs containers from existing or pullable images.

## Development

The project supports Python 3.8 and newer. After installing the development requirements and the library itself:

```bash
ruff check throng_containers tests
mypy --strict throng_containers
pytest
```

Unit tests (in `tests/units`) fake the Docker interaction completely, while end-to-end tests (in `tests/e2e`) execute real commands in real containers and skip automatically when no Docker daemon is available. CI runs the same end-to-end suite against both Docker and Podman.