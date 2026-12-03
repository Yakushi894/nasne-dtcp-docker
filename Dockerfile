FROM python:3.13-slim

# ffprobe/ffmpeg は取得後の確認・m2ts->ts 変換用
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pydtcpip==1.0.3

# 認証情報と SRM の置き場 (ホスト側 ./data をマウントする)
# 中に credentials.env を置くこと
WORKDIR /out
ENTRYPOINT ["pydtcpip", "--data-dir", "/data"]
CMD ["--help"]
