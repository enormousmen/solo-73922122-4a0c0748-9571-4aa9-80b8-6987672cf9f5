"""容器入口。"""
from .web import create_app

app = create_app()

if __name__ == "__main__":
    # 容器内单进程，关闭 reloader 避免启动两次恢复逻辑。
    app.run(host="0.0.0.0", port=8000, use_reloader=False)
