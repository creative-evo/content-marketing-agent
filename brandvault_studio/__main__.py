"""命令行：python -m brandvault_studio run --topic … --product-doc … --packshot … --ref a.mp4 --ref b.mp4 --out runs/x

环境变量：ARK_API_KEY 或 ARK_API_KEY_FILE（必填）；ARK_MODEL_TEXT / IMAGE / VIDEO / AUDIO 可覆盖默认模型。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from brandvault_adapters.ark import ArkClient

from . import pipeline


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="brandvault_studio", description="素材 + 主题 → 9:16 故事短片")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="跑整条流水线（可续跑）")
    p.add_argument("--topic", required=True)
    p.add_argument("--product-doc", required=True, help="产品资料 .docx / .md / .txt")
    p.add_argument("--packshot", required=True, help="真实包装实拍图（白底或浅色背景）")
    p.add_argument("--packshot-rotate", type=int, default=0, choices=(0, 90, 180, 270), help="逆时针旋转角度，让包装文字正过来")
    p.add_argument("--ref", action="append", default=[], help="达人 / 自有实拍视频，可多次给")
    p.add_argument("--out", required=True)
    p.add_argument("--extra", default="", help="额外要求，如目标人群、平台、语气")
    p.add_argument("--stop-after", choices=pipeline.STOPS, help="人工门禁：跑到这一步就停")
    p.add_argument("--no-review", action="store_true", help="不做模型评审（只做 ffmpeg 定量检查）")
    p.add_argument("--no-autofix", action="store_true")
    p.add_argument("--resolution", default="1080p", choices=("720p", "1080p"), help="打样用 720p（约省 55%%）")
    p.add_argument("--max-video-tokens", type=int, help="视频预算闸门：预计超出就在生成视频前停下")
    p.add_argument("--duration", type=int, choices=(15, 30, 60), help="成片时长档位（秒）；不给 = 原 1 分钟规则")
    pr = sub.add_parser("probe", help="免费检查各模型是否已开通")
    pr.add_argument("--kinds", default="text,image,video,audio")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = ArkClient()
    if a.cmd == "probe":
        print(json.dumps(client.probe(tuple(a.kinds.split(","))), ensure_ascii=False, indent=1))
        return 0
    res = pipeline.run(client, topic=a.topic, product_doc=a.product_doc, packshot=a.packshot, refs=a.ref,
                       out_dir=a.out, stop_after=a.stop_after, packshot_rotate=a.packshot_rotate, extra=a.extra,
                       model_review=not a.no_review, autofix=not a.no_autofix, resolution=a.resolution,
                       max_video_tokens=a.max_video_tokens, target_sec=a.duration)
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return 0 if res.get("stage") in (a.stop_after, "done") and not res.get("needs_human") else 2


if __name__ == "__main__":
    sys.exit(main())
