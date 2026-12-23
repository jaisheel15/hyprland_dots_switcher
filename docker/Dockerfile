# Minimal Arch box for running dotswitch tests in isolation.
# Source is mounted read-only at runtime, so rebuilding is only needed if this file changes.
FROM archlinux:latest
RUN pacman -Syu --noconfirm --needed python git && pacman -Scc --noconfirm
RUN useradd -m tester
USER tester
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /src
CMD ["python", "-m", "unittest", "-v"]
