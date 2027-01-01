FROM python:3.13-slim-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates git swig libssl-dev libopus-dev uuid-dev pkg-config
WORKDIR /src
RUN git clone --depth 1 -b 2.16 https://github.com/pjsip/pjproject.git pj
WORKDIR /src/pj
RUN printf '#define PJMEDIA_HAS_VIDEO 0\n#define PJSUA_MAX_CALLS 32\n#define PJ_IOQUEUE_MAX_HANDLES 256\n' \
      > pjlib/include/pj/config_site.h \
 && ./configure --prefix=/opt/pjsip --enable-shared --disable-video --disable-sound \
      --disable-v4l2 --disable-libwebrtc --disable-libyuv --disable-openh264 \
      --disable-ffmpeg --disable-sdl CFLAGS="-O2 -fPIC" CXXFLAGS="-O2 -fPIC" \
 && make dep && make -j"$(nproc)" && make install
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
RUN pip install --no-cache-dir setuptools wheel
RUN cd pjsip-apps/src/swig && make python \
 && cd python && pip install --no-cache-dir --no-build-isolation .
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The fax modem, a program of its own (AGPL-3.0-only, built from unmodified source).
FROM python:3.13-slim-bookworm AS modem
ARG DMODEM_COMMIT=6d465210f18709caad45d9f8804e2a616ff9efea
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates cmake git pkg-config
WORKDIR /src
RUN git init -q . && git fetch -q --depth 1 https://github.com/D-Modem/D-Modem.git "$DMODEM_COMMIT" \
 && git checkout -q FETCH_HEAD
# -u: without it the linker leaves out fax class 2.0, which the bridge needs.
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release -DDMODEM_TESTS=OFF \
      -DCMAKE_EXE_LINKER_FLAGS="-Wl,-u,FAX2_create" \
 && cmake --build build --target dmodemd -j"$(nproc)"

FROM python:3.13-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libopus0 libssl3 libuuid1 libstdc++6 \
 && rm -rf /var/lib/apt/lists/* && useradd --system bridge \
 && install -d -o bridge /data
COPY --from=build /opt/pjsip/lib /opt/pjsip/lib
COPY --from=build /opt/venv /opt/venv
COPY --from=modem /src/build/dmodemd/dmodemd /usr/local/bin/dmodemd
COPY --from=modem /src/COPYING /usr/local/share/doc/dmodemd/COPYING
ENV PATH=/opt/venv/bin:$PATH LD_LIBRARY_PATH=/opt/pjsip/lib PYTHONUNBUFFERED=1 \
    HISTORY_FILE=/data/history.json
WORKDIR /app
COPY bridge bridge
USER bridge
CMD ["python", "-m", "bridge"]
