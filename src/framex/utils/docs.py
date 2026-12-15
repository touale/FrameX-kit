import html
import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from fastapi.responses import HTMLResponse

from framex.config import DocsActionButtonConfig, settings
from framex.consts import DOCS_URL, LOGOUT_URL
from framex.plugin.model import RuntimePluginInfo


def build_docs_action_button_views(action_buttons: list["DocsActionButtonConfig"]) -> list[dict[str, Any]]:
    return [
        {
            "index": index,
            "title": button.title,
            "variant": button.variant,
            "method": button.method,
            "requires_confirmation": button.requires_confirmation,
            "confirmation_message": button.confirmation_message,
            "auth_type": button.auth.type,
            "inputs": []
            if button.method == "LINK"
            else [
                {
                    "name": input_config.name,
                    "label": input_config.label,
                    "placeholder": input_config.placeholder,
                    "default": input_config.default,
                    "required": input_config.required,
                    "target": input_config.target,
                }
                for input_config in button.inputs
            ],
        }
        for index, button in enumerate(action_buttons)
    ]


def extract_docs_action_response_open_url(response_text: str, path: str) -> str | None:
    try:
        current: Any = json.loads(response_text)
    except json.JSONDecodeError:
        return None

    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]

    if not isinstance(current, str) or not current.startswith(("http://", "https://")):
        return None
    return current


def _build_plugin_status_html(plugin_infos: Mapping[str, RuntimePluginInfo] | None) -> str:
    items = []
    loaded_count = failed = pending = 0
    for info in sorted((plugin_infos or {}).values(), key=lambda info: info.plugin_id):
        state = info.status or ("FAILED" if info.load_error else "READY")
        if state == "READY":
            loaded_count += 1
            continue
        if state in {"DISCOVERED", "STARTING"}:
            pending += 1
            label = "Loading plugins..."
        else:
            failed += 1
            label = state
        items.append(
            '<li class="docs-plugin-item">'
            f'<code class="docs-plugin-name" data-status="{state}">{html.escape(info.plugin_id)}</code>'
            f"<span><strong>{label}</strong> {html.escape(info.load_error or '')}</span>"
            "</li>"
        )

    pending_text = f" · {pending} loading" if pending else ""
    summary = f"Plugins: {loaded_count} loaded{pending_text} · {failed} failed"
    overview = (
        '<span class="docs-plugin-overview">'
        '<span class="docs-status-label">Plugins</span>'
        '<span class="docs-plugin-counts">'
        f'<span class="docs-plugin-loaded">{loaded_count} loaded</span>'
        f"{pending_text}"
        '<span class="docs-status-separator" aria-hidden="true"> · </span>'
        f'<span class="{"docs-plugin-failed" if failed else "docs-plugin-empty"}">'
        f"{failed} failed</span>"
        "</span></span>"
    )
    if not items:
        return (
            f'<div id="docs-plugin-status" class="docs-plugin-status" aria-label="{summary}">'
            f'<div class="docs-runtime-header">{overview}</div>'
            "</div>"
        )

    return (
        '<details id="docs-plugin-status" class="docs-plugin-status">'
        f'<summary class="docs-runtime-header" aria-label="{summary}">{overview}</summary>'
        f'<ul class="docs-plugin-list">{"".join(items)}</ul>'
        "</details>"
    )


def build_swagger_ui_html(
    openapi_url: str,
    title: str,
    action_buttons: list[dict[str, Any]] | None = None,
    show_logout: bool = False,
    plugin_infos: Mapping[str, RuntimePluginInfo] | None = None,
) -> HTMLResponse:
    docs_action_buttons = json.dumps(action_buttons or [], ensure_ascii=False)
    logout_enabled = json.dumps(show_logout)
    plugin_status_html = _build_plugin_status_html(plugin_infos)
    return HTMLResponse(
        f"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{title}</title>
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.15/swagger-ui.css" />
    <style>
        :root {{
            --fx-bg: #f6f8fb;
            --fx-card: #ffffff;
            --fx-border: #e6eaf0;
            --fx-border-soft: #eef2f6;
            --fx-text: #1f2a37;
            --fx-text-soft: #475467;
            --fx-text-muted: #98a2b3;
            --fx-link: #175cd3;
            --fx-link-hover: #1849a9;
            --fx-shadow: 0 1px 2px rgba(16, 24, 40, 0.04);
        }}

        html, body {{
            margin: 0;
            padding: 0;
            background: var(--fx-bg);
        }}

        body {{
            font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont,
                "Segoe UI", sans-serif;
            color: var(--fx-text);
        }}

        .swagger-ui {{
            max-width: 1600px;
            margin: 0 auto;
            padding: 16px 12px 28px;
        }}

        .swagger-ui .topbar {{
            display: none;
        }}

        .swagger-ui .information-container {{
            padding-bottom: 4px;
        }}

        .swagger-ui .info {{
            margin: 0 0 14px 0;
        }}

        .swagger-ui .docs-header-actions {{
            float: right;
            display: flex;
            align-items: center;
            justify-content: flex-end;
            gap: 8px;
        }}

        .swagger-ui .docs-logout-form {{
            margin: 0;
        }}

        .swagger-ui .docs-header-actions .auth-wrapper > .authorize,
        .swagger-ui .docs-logout-button {{
            appearance: none;
            margin: 0;
            border: 1px solid #fda29b;
            border-radius: 8px;
            background: #fff;
            color: #b42318;
            padding: 7px 12px;
            font-size: 12.5px;
            font-weight: 600;
            line-height: 16px;
            cursor: pointer;
            box-shadow: var(--fx-shadow);
        }}

        .swagger-ui .docs-header-actions .auth-wrapper > .authorize {{
            display: flex;
            align-items: center;
            gap: 8px;
            color: #067647;
            border-color: #75e0a7;
        }}

        .swagger-ui .docs-header-actions .auth-wrapper > .authorize span {{
            padding: 0;
        }}

        .swagger-ui .docs-header-actions .auth-wrapper > .authorize svg {{
            width: 16px;
            height: 16px;
            color: inherit;
        }}

        .swagger-ui .docs-header-actions .auth-wrapper > .authorize:is(:hover, .locked) {{
            background: #ecfdf3;
        }}

        .swagger-ui .docs-logout-button:hover {{
            background: #fef3f2;
        }}

        .swagger-ui .docs-plugin-status {{
            width: 100%;
            box-sizing: border-box;
            margin: 0;
        }}

        .swagger-ui .docs-runtime-header {{
            display: flex;
            flex-wrap: wrap;
            align-items: baseline;
            gap: 8px 20px;
            width: fit-content;
            max-width: 100%;
            margin: 0;
            padding: 3px 0;
            list-style: none;
        }}

        .swagger-ui .docs-runtime-header::-webkit-details-marker {{
            display: none;
        }}

        .swagger-ui details.docs-plugin-status > summary {{
            cursor: pointer;
        }}

        .swagger-ui details.docs-plugin-status > summary:hover .docs-plugin-failed {{
            text-decoration: underline;
            text-underline-offset: 3px;
        }}

        .swagger-ui details.docs-plugin-status > summary:focus-visible {{
            outline: 2px solid var(--fx-link);
            outline-offset: 3px;
        }}

        .swagger-ui .docs-plugin-overview {{
            display: inline-flex;
            align-items: baseline;
            gap: 8px;
            padding-left: 20px;
            border-left: 1px solid var(--fx-border);
        }}

        .swagger-ui .docs-runtime-header .docs-status-label,
        .swagger-ui .docs-runtime-header > p strong {{
            margin: 0;
            color: #667085;
            font-size: 12.5px;
            font-weight: 500;
            line-height: 20px;
        }}

        .swagger-ui .docs-plugin-counts {{
            color: var(--fx-text-soft);
            font-size: 12.5px;
            font-weight: 400;
            line-height: 20px;
            white-space: nowrap;
        }}

        .swagger-ui .docs-plugin-loaded {{
            color: var(--fx-text-soft);
        }}

        .swagger-ui .docs-plugin-failed {{
            color: #b42318;
            font-weight: 500;
        }}

        .swagger-ui .docs-status-separator,
        .swagger-ui .docs-plugin-empty {{
            color: #667085;
        }}

        .swagger-ui details.docs-plugin-status .docs-plugin-overview::after {{
            align-self: center;
            width: 6px;
            height: 6px;
            margin: -3px 2px 0 1px;
            border-right: 1.5px solid #667085;
            border-bottom: 1.5px solid #667085;
            content: "";
            transform: rotate(45deg);
            transition: transform 120ms ease;
        }}

        .swagger-ui details.docs-plugin-status[open] .docs-plugin-overview::after {{
            transform: rotate(225deg);
        }}

        .swagger-ui .docs-plugin-list {{
            width: 100%;
            box-sizing: border-box;
            margin: 8px 0 0;
            padding: 10px 12px;
            list-style: none;
            border: 1px solid var(--fx-border);
            border-radius: 6px;
            background: var(--fx-card);
        }}

        .swagger-ui .docs-plugin-list > li {{
            display: grid;
            grid-template-columns: minmax(100px, 180px) minmax(0, 1fr);
            gap: 3px 12px;
            margin: 0;
            color: var(--fx-text-soft);
            font-size: 13px;
            font-weight: 400;
            line-height: 18px;
            overflow-wrap: anywhere;
        }}

        .swagger-ui .docs-plugin-item + .docs-plugin-item {{
            margin-top: 4px;
        }}

        .swagger-ui .docs-plugin-list .docs-plugin-name {{
            padding: 0;
            background: transparent;
            color: #b42318;
            font-size: 12px;
            font-weight: 500;
            letter-spacing: normal;
        }}

        .swagger-ui .docs-plugin-name:is([data-status="STARTING"], [data-status="DISCOVERED"]) {{
            color: #93370d;
        }}

        .swagger-ui .info .title {{
            color: var(--fx-text);
            font-size: 26px;
            font-weight: 700;
            letter-spacing: 0.2px;
        }}

        .swagger-ui .info .description {{
            margin: 8px 0 0;
        }}

        .swagger-ui .info .description .renderedMarkdown {{
            margin: 0;
        }}

        .swagger-ui .info .docs-runtime-header > p {{
            display: inline-flex;
            align-items: baseline;
            gap: 8px;
            min-width: 0;
            max-width: 100%;
            margin: 0;
        }}

        .swagger-ui .info .docs-runtime-header > p code {{
            min-width: 0;
            padding: 0;
            background: transparent;
            color: var(--fx-text);
            font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
            font-size: 12.5px;
            font-weight: 400;
            line-height: 20px;
            overflow-wrap: anywhere;
        }}

        .swagger-ui .info .docs-runtime-header > p:first-child code {{
            font-weight: 500;
        }}

        .swagger-ui .scheme-container {{
            background: transparent;
            box-shadow: none;
            padding: 0;
            margin: 0 0 8px 0;
        }}

        /* Show the native Authorize control only after it moves into the header. */
        .swagger-ui .scheme-container .auth-wrapper {{
            display: none;
        }}

        .swagger-ui .opblock-tag-section {{
            margin-bottom: 8px;
            border: 1px solid var(--fx-border);
            border-radius: 12px;
            overflow: hidden;
            background: var(--fx-card);
            box-shadow: var(--fx-shadow);
        }}

        .swagger-ui .opblock-tag {{
            display: grid !important;
            grid-template-columns: 420px minmax(0, 1fr) 28px;
            column-gap: 18px;
            align-items: center;
            padding: 9px 14px !important;
            margin: 0 !important;
            background: #fff;
            border-bottom: 1px solid var(--fx-border-soft);
        }}

        .swagger-ui .opblock-tag:hover {{
            background: #fafbfc;
        }}

        .swagger-ui .opblock-tag .nostyle {{
            grid-column: 1;
            min-width: 0;
            margin: 0;
            white-space: normal !important;
            word-break: break-word;
            overflow-wrap: anywhere;
            line-height: 1.3;
            font-size: 15px !important;
            font-weight: 700 !important;
            color: var(--fx-text) !important;
        }}

        .swagger-ui .opblock-tag small {{
            grid-column: 2;
            display: block !important;
            min-width: 0;
            margin: 0 !important;
            padding: 0 !important;
            white-space: normal !important;
            color: var(--fx-text-soft) !important;
            font-size: 12.5px !important;
            line-height: 1.45 !important;
        }}

        .swagger-ui .opblock-tag small .markdown {{
            margin: 0 !important;
            padding: 0 !important;
        }}

        .swagger-ui .opblock-tag small .markdown p {{
            margin: 0 !important;
            padding: 0 !important;
        }}

        .swagger-ui .opblock-tag small .markdown p:first-child {{
            margin-bottom: 3px !important;
            color: var(--fx-text) !important;
            font-size: 13.5px !important;
            line-height: 1.5 !important;
            letter-spacing: 0.05px;
            max-width: 760px;
        }}

        .swagger-ui .opblock-tag small .markdown p:first-child strong {{
            font-weight: 600 !important;
            color: var(--fx-text) !important;
        }}

        .swagger-ui .opblock-tag small .markdown p:last-child {{
            color: var(--fx-text-soft) !important;
            font-size: 12px !important;
            line-height: 1.4 !important;
        }}

        .swagger-ui .opblock-tag small a {{
            color: var(--fx-link);
            text-decoration: none;
            font-weight: 500;
        }}

        .swagger-ui .opblock-tag small a:hover {{
            color: var(--fx-link-hover);
            text-decoration: underline;
        }}

        .swagger-ui .opblock-tag > button {{
            grid-column: 3 !important;
            justify-self: end !important;
            align-self: center !important;
            margin: 0 !important;
            padding: 0 !important;
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            width: 24px;
            height: 24px;
        }}

        .swagger-ui .opblock-tag > button svg {{
            display: block !important;
            width: 20px !important;
            height: 20px !important;
            opacity: 0.75;
            transition: all 0.15s ease;
        }}

        .swagger-ui .opblock-tag:hover > button svg {{
            opacity: 1;
            transform: translateX(2px);
        }}

        .swagger-ui .opblock {{
            margin: 0 !important;
            border-radius: 0 !important;
            box-shadow: none !important;
        }}

        .swagger-ui .opblock:last-child {{
            border-bottom: none !important;
        }}

        .swagger-ui .opblock-summary-path,
        .swagger-ui .opblock-summary-description {{
            white-space: normal !important;
            word-break: break-word;
        }}

        .swagger-ui .tag-toolbar {{
            display: flex;
            justify-content: flex-end;
            gap: 8px;
            flex-wrap: wrap;
            margin: 0 0 8px 0;
        }}

        .swagger-ui .tag-toolbar button {{
            appearance: none;
            border: 1px solid var(--fx-border);
            background: #fff;
            color: var(--fx-text);
            border-radius: 8px;
            padding: 6px 12px;
            font-size: 12.5px;
            font-weight: 600;
            cursor: pointer;
            box-shadow: var(--fx-shadow);
        }}

        .swagger-ui .tag-toolbar button:hover {{
            background: #f9fafb;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-primary {{
            border-color: #6d9ae7;
            background: #6d9ae7;
            color: #fff;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-primary:hover {{
            background: #1849a9;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-success {{
            border-color: #7cbd3e;
            background: #7cbd3e;
            color: #fff;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-success:hover {{
            background: #027a48;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-warning {{
            border-color: #dc6803;
            background: #dc6803;
            color: #fff;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-warning:hover {{
            background: #b54708;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-danger {{
            border-color: #ce6a63;
            background: #ce6a63;
            color: #fff;
        }}

        .swagger-ui .tag-toolbar .docs-action-button-danger:hover {{
            background: #b42318;
        }}

        .docs-action-modal-backdrop {{
            position: fixed;
            inset: 0;
            z-index: 9999;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
            background: rgba(15, 23, 42, 0.32);
        }}

        .docs-action-modal {{
            width: min(420px, 100%);
            border: 1px solid var(--fx-border);
            border-radius: 8px;
            background: #fff;
            box-shadow: 0 20px 40px rgba(15, 23, 42, 0.18);
        }}

        .docs-action-modal-header {{
            padding: 14px 16px;
            border-bottom: 1px solid var(--fx-border-soft);
            color: var(--fx-text);
            font-size: 15px;
            font-weight: 700;
        }}

        .docs-action-modal-body {{
            display: grid;
            gap: 12px;
            padding: 16px;
        }}

        .docs-action-modal-field {{
            display: grid;
            gap: 6px;
        }}

        .docs-action-modal-field label {{
            color: var(--fx-text);
            font-size: 12.5px;
            font-weight: 600;
        }}

        .docs-action-modal-field input {{
            width: 100%;
            box-sizing: border-box;
            border: 1px solid var(--fx-border);
            border-radius: 6px;
            padding: 8px 10px;
            color: var(--fx-text);
            font-size: 13px;
        }}

        .docs-action-modal-footer {{
            display: flex;
            justify-content: flex-end;
            gap: 8px;
            padding: 12px 16px 16px;
        }}

        .docs-action-modal-footer button {{
            appearance: none;
            border: 1px solid var(--fx-border);
            border-radius: 8px;
            background: #fff;
            color: var(--fx-text);
            padding: 7px 12px;
            font-size: 12.5px;
            font-weight: 600;
            cursor: pointer;
        }}

        .docs-action-modal-footer button[type="submit"] {{
            border-color: var(--fx-link);
            background: var(--fx-link);
            color: #fff;
        }}

        @media (max-width: 1400px) {{
            .swagger-ui .opblock-tag {{
                grid-template-columns: 360px minmax(0, 1fr) 28px;
            }}

            .swagger-ui .opblock-tag small .markdown p:first-child {{
                max-width: 680px;
            }}
        }}

        @media (max-width: 1100px) {{
            .swagger-ui .opblock-tag {{
                grid-template-columns: 300px minmax(0, 1fr) 28px;
                column-gap: 14px;
            }}

            .swagger-ui .opblock-tag small .markdown p:first-child {{
                max-width: none;
            }}
        }}

        @media (max-width: 900px) {{
            .swagger-ui .info .docs-header-actions {{
                float: none;
                margin-bottom: 16px;
            }}

            .swagger-ui .docs-runtime-header {{
                gap: 5px 16px;
            }}

            .swagger-ui .docs-plugin-overview {{
                padding-left: 0;
                border: 0;
            }}

            .swagger-ui .docs-plugin-list > li {{
                grid-template-columns: 1fr;
            }}

            .swagger-ui .opblock-tag {{
                grid-template-columns: 1fr;
                row-gap: 6px;
            }}

            .swagger-ui .opblock-tag .nostyle,
            .swagger-ui .opblock-tag small,
            .swagger-ui .opblock-tag > button {{
                grid-column: auto !important;
            }}

            .swagger-ui .opblock-tag > button {{
                justify-self: end !important;
            }}
        }}

    </style>
</head>
<body>
    <template id="docs-plugin-status-template">{plugin_status_html}</template>
    <div id="swagger-ui"></div>

    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.15/swagger-ui-bundle.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.32.15/swagger-ui-standalone-preset.js"></script>
    <script>
        let swaggerReady = false;
        let apiKeyEnabled = false;
        const docsActionButtons = {docs_action_buttons};
        const logoutEnabled = {logout_enabled};

        function getTagExpansionState() {{
            const tags = window.ui.specSelectors.taggedOperations().keySeq();
            const allExpanded = tags.size > 0 && tags.every((tag) =>
                window.ui.layoutSelectors.isShown(["operations-tag", tag], false)
            );
            return {{ tags, allExpanded }};
        }}

        function syncToolbarText() {{
            const btn = document.getElementById("toggle-all-tags");
            if (!swaggerReady || !btn) return;

            const {{ allExpanded }} = getTagExpansionState();
            const text = allExpanded ? "收起全部" : "展开全部";
            if (btn.textContent !== text) btn.textContent = text;
        }}

        function toggleAllTags() {{
            if (!swaggerReady) return;

            const {{ tags, allExpanded }} = getTagExpansionState();
            tags.forEach((tag) => {{
                window.ui.layoutActions.show(["operations-tag", tag], !allExpanded);
            }});

            syncToolbarText();
        }}

        function collectDocsActionInputs(buttonConfig) {{
            const inputs = Array.isArray(buttonConfig.inputs) ? buttonConfig.inputs : [];
            if (inputs.length === 0) {{
                return Promise.resolve({{}});
            }}

            return new Promise((resolve) => {{
                const backdrop = document.createElement("div");
                backdrop.className = "docs-action-modal-backdrop";

                const modal = document.createElement("form");
                modal.className = "docs-action-modal";
                modal.noValidate = false;

                const header = document.createElement("div");
                header.className = "docs-action-modal-header";
                header.textContent = buttonConfig.title || "执行操作";
                modal.appendChild(header);

                const body = document.createElement("div");
                body.className = "docs-action-modal-body";

                inputs.forEach((inputConfig, inputIndex) => {{
                    const field = document.createElement("div");
                    field.className = "docs-action-modal-field";

                    const inputId = "docs-action-input-" + buttonConfig.index + "-" + inputIndex;
                    const label = document.createElement("label");
                    label.htmlFor = inputId;
                    label.textContent = (inputConfig.label || inputConfig.name || "Input") + (inputConfig.required ? " *" : "");

                    const input = document.createElement("input");
                    input.id = inputId;
                    input.name = inputConfig.name || "";
                    input.type = "text";
                    input.placeholder = inputConfig.placeholder || "";
                    input.value = inputConfig.default || "";
                    input.required = !!inputConfig.required;

                    field.appendChild(label);
                    field.appendChild(input);
                    body.appendChild(field);
                }});

                modal.appendChild(body);

                const footer = document.createElement("div");
                footer.className = "docs-action-modal-footer";

                const cancelButton = document.createElement("button");
                cancelButton.type = "button";
                cancelButton.textContent = "取消";

                const submitButton = document.createElement("button");
                submitButton.type = "submit";
                submitButton.textContent = "执行";

                footer.appendChild(cancelButton);
                footer.appendChild(submitButton);
                modal.appendChild(footer);
                backdrop.appendChild(modal);
                document.body.appendChild(backdrop);

                const close = (value) => {{
                    backdrop.remove();
                    resolve(value);
                }};

                cancelButton.addEventListener("click", () => close(null));
                backdrop.addEventListener("click", (event) => {{
                    if (event.target === backdrop) {{
                        close(null);
                    }}
                }});

                modal.addEventListener("submit", (event) => {{
                    event.preventDefault();
                    if (!modal.reportValidity()) {{
                        return;
                    }}

                    const values = {{}};
                    Array.from(modal.querySelectorAll("input[name]")).forEach((input) => {{
                        values[input.name] = input.value;
                    }});
                    close(values);
                }});

                const firstInput = modal.querySelector("input");
                if (firstInput) {{
                    firstInput.focus();
                    firstInput.select();
                }}
            }});
        }}

        function collectDocsActionAuth(buttonConfig) {{
            const authPayload = {{}};
            if (buttonConfig.auth_type === "password") {{
                const password = window.prompt("请输入操作密码");
                if (password === null) {{
                    return null;
                }}
                authPayload.password = password;
            }}
            return authPayload;
        }}

        function redirectToDocsActionOauth(response) {{
            const redirectUrl = response.headers.get("X-FrameX-OAuth-Redirect");
            if (!redirectUrl) {{
                return false;
            }}
            window.location.assign(redirectUrl);
            return true;
        }}

        async function openDocsActionButton(buttonConfig, triggerButton) {{
            if (buttonConfig.auth_type === "oauth") {{
                window.open("/docs/action-buttons/" + buttonConfig.index + "/open", "_blank", "noopener,noreferrer");
                return;
            }}

            const authPayload = collectDocsActionAuth(buttonConfig);
            if (authPayload === null) {{
                return;
            }}

            const originalText = triggerButton.textContent;
            triggerButton.disabled = true;
            triggerButton.textContent = "请求中...";

            try {{
                const response = await fetch("/docs/action-buttons/" + buttonConfig.index + "/open", {{
                    method: "POST",
                    credentials: "same-origin",
                    headers: {{
                        "Content-Type": "application/json"
                    }},
                    body: JSON.stringify({{
                        auth: authPayload
                    }})
                }});

                if (response.status === 401 && redirectToDocsActionOauth(response)) {{
                    return;
                }}

                const responseText = await response.text();
                let data = null;
                try {{
                    data = JSON.parse(responseText);
                }} catch (_error) {{
                    data = null;
                }}

                if (data && data.open_url) {{
                    window.open(data.open_url, "_blank", "noopener,noreferrer");
                    return;
                }}

                alert("状态码: " + response.status + "\\n\\n" + responseText);
            }} catch (error) {{
                alert("请求失败: " + error);
            }} finally {{
                triggerButton.disabled = false;
                triggerButton.textContent = originalText;
            }}
        }}

        async function invokeDocsActionButton(buttonConfig, triggerButton) {{
            if (buttonConfig.requires_confirmation) {{
                const confirmationMessage = buttonConfig.confirmation_message || ("确认执行: " + (buttonConfig.title || "执行操作") + "?");
                if (!window.confirm(confirmationMessage)) {{
                    return;
                }}
            }}

            if (buttonConfig.method === "LINK") {{
                await openDocsActionButton(buttonConfig, triggerButton);
                return;
            }}

            const inputValues = await collectDocsActionInputs(buttonConfig);
            if (inputValues === null) {{
                return;
            }}

            const authPayload = collectDocsActionAuth(buttonConfig);
            if (authPayload === null) {{
                return;
            }}

            const originalText = triggerButton.textContent;
            triggerButton.disabled = true;
            triggerButton.textContent = "请求中...";

            try {{
                const response = await fetch("/docs/action-buttons/" + buttonConfig.index + "/invoke", {{
                    method: "POST",
                    credentials: "same-origin",
                    headers: {{
                        "Content-Type": "application/json"
                    }},
                    body: JSON.stringify({{
                        inputs: inputValues,
                        auth: authPayload
                    }})
                }});

                if (response.status === 401) {{
                    const redirectUrl = response.headers.get("X-FrameX-OAuth-Redirect");
                    if (redirectUrl) {{
                        alert("Your login session has expired. You will be redirected to sign in again.");
                        window.location.assign(redirectUrl);
                        return;
                    }}
                }}

                if (response.status === 401 && redirectToDocsActionOauth(response)) {{
                    return;
                }}

                const responseText = await response.text();
                let data = null;
                try {{
                    data = JSON.parse(responseText);
                }} catch (_error) {{
                    data = null;
                }}

                if (data && Object.prototype.hasOwnProperty.call(data, "body")) {{
                    if (data.open_url) {{
                        window.open(data.open_url, "_blank", "noopener,noreferrer");
                    }}
                    alert("状态码: " + data.status_code + "\\n\\n" + data.body);
                    return;
                }}

                alert("状态码: " + response.status + "\\n\\n" + responseText);
            }} catch (error) {{
                alert("请求失败: " + error);
            }} finally {{
                triggerButton.disabled = false;
                triggerButton.textContent = originalText;
            }}
        }}

        function insertToolbar() {{
            if (!swaggerReady || document.querySelector(".swagger-ui .tag-toolbar")) return;

            const container = document.querySelector(".swagger-ui .information-container");
            if (!container) return;

            const toolbar = document.createElement("div");
            toolbar.className = "tag-toolbar";

            docsActionButtons.forEach((buttonConfig) => {{
                const actionButton = document.createElement("button");
                actionButton.type = "button";
                actionButton.className = "docs-action-button-" + (buttonConfig.variant || "default");
                actionButton.textContent = buttonConfig.title || "执行操作";
                actionButton.addEventListener("click", () => invokeDocsActionButton(buttonConfig, actionButton));
                toolbar.appendChild(actionButton);
            }});

            const toggleButton = document.createElement("button");
            toggleButton.type = "button";
            toggleButton.id = "toggle-all-tags";
            toggleButton.textContent = "展开全部";
            toolbar.appendChild(toggleButton);

            container.appendChild(toolbar);

            toggleButton.addEventListener("click", toggleAllTags);

            syncToolbarText();
        }}

        function hasApiKeyOperations() {{
            const spec = window.ui.specSelectors;
            const apiKeys = spec.securityDefinitions()?.filter((scheme) => scheme.get("type") === "apiKey");
            if (!apiKeys?.size) return false;

            const defaults = spec.security();
            return spec.operations().some((operation) => {{
                const security = operation.getIn(["operation", "security"], defaults);
                return security.some((requirement) => requirement.some((_, name) => apiKeys.has(name)));
            }});
        }}

        function insertHeaderActions() {{
            if (!swaggerReady || (!apiKeyEnabled && !logoutEnabled)) return;
            if (document.querySelector(".docs-header-actions")) return;

            const info = document.querySelector(".swagger-ui .info");
            const auth = document.querySelector(".swagger-ui .scheme-container .auth-wrapper");
            if (!info || (apiKeyEnabled && !auth)) return;

            const actions = document.createElement("div");
            actions.className = "docs-header-actions";
            info.prepend(actions);
            if (apiKeyEnabled) actions.appendChild(auth);

            if (!logoutEnabled) return;
            const form = document.createElement("form");
            form.className = "docs-logout-form";
            form.method = "post";
            form.action = "{LOGOUT_URL}";
            form.addEventListener("submit", (event) => {{
                if (!window.confirm("Are you sure you want to sign out?")) event.preventDefault();
            }});

            const button = document.createElement("button");
            button.type = "submit";
            button.className = "docs-logout-button";
            button.textContent = "Sign out";
            form.appendChild(button);

            actions.appendChild(form);
        }}

        function insertPluginStatus() {{
            if (!swaggerReady || document.getElementById("docs-plugin-status")) return;

            const info = document.querySelector(".swagger-ui .info");
            const template = document.getElementById("docs-plugin-status-template");
            if (!info || !(template instanceof HTMLTemplateElement)) return;

            const status = template.content.firstElementChild?.cloneNode(true);
            if (!status) return;

            const runtimeStatus = info.querySelector(".description .renderedMarkdown");
            const header = status.querySelector(".docs-runtime-header");
            if (!runtimeStatus || !header) return;
            header.prepend(...Array.from(runtimeStatus.children));
            runtimeStatus.appendChild(status);
        }}

        function getTagDescriptionLink(target) {{
            const link = target.closest(".swagger-ui .opblock-tag small a");
            return link instanceof HTMLAnchorElement ? link : null;
        }}

        function formatReleaseDate(releasedAt) {{
            if (!releasedAt) return "";

            const releaseDate = new Date(releasedAt);
            if (Number.isNaN(releaseDate.getTime())) return "";

            const today = new Date();
            const todayValue = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate());
            const releaseValue = Date.UTC(
                releaseDate.getFullYear(),
                releaseDate.getMonth(),
                releaseDate.getDate()
            );
            const daysAgo = Math.round((todayValue - releaseValue) / 86400000);
            if (daysAgo < 0) return "";
            if (daysAgo === 0) return "Today";
            if (daysAgo === 1) return "Yesterday";
            if (daysAgo <= 7) return daysAgo + " days ago";

            const year = releaseDate.getFullYear();
            const month = String(releaseDate.getMonth() + 1).padStart(2, "0");
            const day = String(releaseDate.getDate()).padStart(2, "0");
            return year + "-" + month + "-" + day;
        }}

        function hydrateLatestReleaseLinks() {{
            const releaseLinks = document.querySelectorAll('.swagger-ui .opblock-tag small a[href*="/docs/plugin-release?plugin="]');
            releaseLinks.forEach((link) => {{
                if (!(link instanceof HTMLAnchorElement) || link.dataset.releaseHydrated === "true") {{
                    return;
                }}

                link.dataset.releaseHydrated = "true";
                fetch(link.href, {{ credentials: "same-origin" }})
                    .then((response) => response.ok ? response.json() : null)
                    .then((data) => {{
                        if (!data || !data.has_update || !data.latest_version) {{
                            link.remove();
                            return;
                        }}

                        const releaseDate = formatReleaseDate(data.released_at);
                        link.textContent = "⬆️ Update: " + data.latest_version
                            + (releaseDate ? " (" + releaseDate + ")" : "");
                        if (data.repo_url) {{
                            link.href = data.repo_url;
                        }}
                    }})
                    .catch(() => {{
                        link.remove();
                    }});
            }});
        }}

        document.addEventListener("pointerdown", (event) => {{
            const link = getTagDescriptionLink(event.target);
            if (!link) return;

            event.stopPropagation();
            if (link.href.includes("/docs/plugin-config?plugin=")) {{
                event.preventDefault();
            }}
        }}, true);

        document.addEventListener("click", (event) => {{
            const link = getTagDescriptionLink(event.target);
            if (!link) return;

            event.stopPropagation();
            if (!link.href.includes("/docs/plugin-config?plugin=")) {{
                return;
            }}

            event.preventDefault();
            window.open(link.href, "_blank", "noopener,noreferrer");
        }}, true);

        window.ui = SwaggerUIBundle({{
            url: "{openapi_url}",
            dom_id: "#swagger-ui",
            deepLinking: false,
            persistAuthorization: false,
            docExpansion: "none",
            defaultModelsExpandDepth: -1,
            displayRequestDuration: true,
            presets: [
                SwaggerUIBundle.presets.apis,
                SwaggerUIStandalonePreset
            ],
            layout: "BaseLayout",
            onComplete: function() {{
                apiKeyEnabled = hasApiKeyOperations();
                swaggerReady = true;
                insertHeaderActions();
                insertPluginStatus();
                insertToolbar();
                hydrateLatestReleaseLinks();
            }}
        }});

        const observer = new MutationObserver(() => {{
            insertHeaderActions();
            const keyInput = document.querySelector(".swagger-ui .dialog-ux #api_key_value");
            if (keyInput && keyInput.type !== "password") {{
                keyInput.type = "password";
                keyInput.autocomplete = "off";
            }}
            insertPluginStatus();
            insertToolbar();
            syncToolbarText();
            hydrateLatestReleaseLinks();
        }});

        observer.observe(document.body, {{
            childList: true,
            subtree: true
        }});
    </script>
</body>
</html>
        """
    )


def build_logout_html() -> HTMLResponse:
    return HTMLResponse(
        f"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Signed out - FrameX</title>
    <style>
        :root {{
            --fx-bg: #f6f8fb;
            --fx-text: #1f2a37;
            --fx-text-soft: #475467;
            --fx-text-muted: #98a2b3;
            --fx-link: #6d9ae7;
            --fx-link-hover: #1849a9;
        }}

        * {{ box-sizing: border-box; }}

        html, body {{ margin: 0; min-height: 100%; }}

        body {{
            background: var(--fx-bg);
            color: var(--fx-text);
            font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        }}

        .logout-page {{
            display: grid;
            min-height: 100svh;
            place-items: center;
            padding: 24px;
        }}

        .logout-content {{
            width: min(360px, 100%);
            text-align: center;
        }}

        .logout-brand {{
            margin: 0 0 16px;
            color: var(--fx-text-muted);
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.08em;
        }}

        h1 {{
            margin: 0 0 8px;
            font-size: 26px;
            font-weight: 700;
            letter-spacing: 0.2px;
            line-height: 1.3;
        }}

        .logout-description {{
            margin: 0 0 24px;
            color: var(--fx-text-soft);
            font-size: 13px;
            line-height: 1.6;
        }}

        .login-link {{
            display: inline-block;
            padding: 8px 14px;
            border: 1px solid var(--fx-link);
            border-radius: 8px;
            background: var(--fx-link);
            color: #fff;
            font-size: 12.5px;
            font-weight: 600;
            text-decoration: none;
        }}

        .login-link:hover {{ background: var(--fx-link-hover); }}
        .login-link:focus-visible {{ outline: 2px solid var(--fx-link-hover); outline-offset: 2px; }}
    </style>
</head>
<body>
    <main class="logout-page">
        <section class="logout-content" aria-labelledby="logout-title">
            <p class="logout-brand">FrameX Docs</p>
            <h1 id="logout-title">Signed out</h1>
            <p class="logout-description">Your FrameX session has ended.</p>
            <a class="login-link" href="{DOCS_URL}">Sign in again</a>
        </section>
    </main>
</body>
</html>
        """,
        headers={"Cache-Control": "no-store"},
    )


def _format_plugin_release_view(plugin_name: str | None = None) -> str:
    if not plugin_name:
        return ""
    plugin_query = quote(plugin_name)
    return f" [](/docs/plugin-release?plugin={plugin_query})"


def _format_plugin_config_view(plugin_name: str | None = None) -> str:
    if not plugin_name or not settings.auth.oauth:
        return ""
    plugin_query = quote(plugin_name)
    return f"[⚙️ View Config](/docs/plugin-config?plugin={plugin_query})"


def build_plugin_description(
    author: str,
    version: str,
    description: str,
    repo: str,
    plugin_name: str | None = None,
) -> str:

    latest_release = _format_plugin_release_view(plugin_name)
    config_view = _format_plugin_config_view(plugin_name)
    config_suffix = f" · {config_view}" if config_view else ""
    return f"**{description}**{latest_release}\n\n\n👤 {author} · 🧩 {version} · [🔗 Repo]({repo}){config_suffix}"
