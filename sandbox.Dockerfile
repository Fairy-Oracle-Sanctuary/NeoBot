# 使用一个轻量级的 Python 官方镜像作为基础
FROM python:3.11-slim

# 创建非特权沙箱用户并配置只读友好的工作目录
RUN groupadd -g 10001 sandbox \
    && useradd -u 10001 -g 10001 -m -s /usr/sbin/nologin sandbox \
    && mkdir -p /sandbox \
    && chown -R sandbox:sandbox /sandbox

WORKDIR /sandbox

USER 10001:10001

# 默认的启动命令是 python，这样容器启动时可以直接执行 .py 文件
CMD ["python"]
