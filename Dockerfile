FROM python:3.13-slim

# ffprobe/ffmpeg は取得後の確認・m2ts->ts 変換用
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

# pydtcpip は 2026-12-15 に PyPI / GitHub から消滅したため、公開済みイメージから
# 抜き出した無変更の 1.0.3 (MIT) を vendor/ の wheel から入れる (依存のみ PyPI)
COPY vendor/pydtcpip-1.0.3-py3-none-any.whl /tmp/
RUN pip install --no-cache-dir /tmp/pydtcpip-1.0.3-py3-none-any.whl

# 認証情報と SRM の置き場 (ホスト側 ./data をマウントする)
# 中に credentials.env を置くこと
WORKDIR /out
ENTRYPOINT ["pydtcpip", "--data-dir", "/data"]
CMD ["--help"]
