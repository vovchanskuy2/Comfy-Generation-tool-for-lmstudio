from mcp.server.fastmcp import FastMCP
from comfy_generator import generate_asset

mcp = FastMCP("ComfyUI")


@mcp.tool()
def generate_asset_tool(
    prompt: str,
    workflow_type: str = None,
    size: str = None
) -> str:
    """
    Генерирует 2D изображение или 3D модель через ComfyUI.
    
    Параметры:
    - prompt: описание того, что нужно сгенерировать
    - workflow_type: people, buildings, general или 3d_simple (если None - определит автоматически)
    - size: 512x512, 512x768 или 768x512 (если None - подберёт автоматически)
    """
    try:
        result = generate_asset(prompt, workflow_type, size)
        return str(result)
    except Exception as e:
        return f"ERROR: {str(e)}"


if __name__ == "__main__":
    print("ComfyUI MCP Server STARTING...")
    mcp.run()