import argparse
import asyncio
import sys
from bilibili_api import login_v2


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    return f"{value[:3]}***{value[-3:]}"


async def main(show_secrets: bool = False):
    print("请使用 Bilibili 手机 App 扫描二维码登录")
    qr = login_v2.QrCodeLogin()
    await qr.generate_qrcode()
    print(qr.get_qrcode_terminal())

    while not qr.has_done():
        await qr.check_state()
        await asyncio.sleep(2)

    credential = qr.get_credential()
    print("登录成功！")
    if not show_secrets:
        print("（默认脱敏显示，避免凭据残留终端日志；如需查看明文请加 --show-secrets 参数）")
        print(f'BILIBILI_SESSDATA="{_mask(credential.sessdata or "")}"')
        print(f'BILIBILI_BILI_JCT="{_mask(credential.bili_jct or "")}"')
        print(f'BILIBILI_BUVID3="{_mask(credential.buvid3 or "")}"')
        print(f'BILIBILI_DEDEUSERID="{_mask(credential.dedeuserid or "")}"')
    else:
        print("⚠️ 请将以下凭据妥善写入权限为 600 的 .env 文件，切勿提交到代码仓库或截图分享：", file=sys.stderr)
        print(f'BILIBILI_SESSDATA="{credential.sessdata}"')
        print(f'BILIBILI_BILI_JCT="{credential.bili_jct}"')
        print(f'BILIBILI_BUVID3="{credential.buvid3}"')
        print(f'BILIBILI_DEDEUSERID="{credential.dedeuserid}"')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Bilibili 二维码登录辅助脚本")
    parser.add_argument(
        "--show-secrets",
        action="store_true",
        help="在终端输出明文凭据（请确保当前环境安全）",
    )
    args = parser.parse_args()
    asyncio.run(main(show_secrets=args.show_secrets))
