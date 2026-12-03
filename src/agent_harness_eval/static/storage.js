"use strict";

function formatDiskLine(disk) {
  if (!disk) return "无法读取磁盘剩余空间";
  const status = disk.low_space ? "空间偏低（建议至少预留 20 GiB）" : "空间充足";
  return `剩余 ${disk.free_gib} GiB / 总计 ${disk.total_gib} GiB（已用 ${disk.used_pct}% · ${status}）`;
}

async function renderStorage(token) {
  const data = await api("/api/settings/storage");
  if (epoch !== token) return;

  const shell = el("div", undefined, "models-page");
  const header = rsiHeader(
    "存储设置",
    "测评数据集、实验产物与 Agent 版本体积较大，请将其配置在容量充足的数据盘，避免占满系统盘（如 Windows C 盘）。",
    [],
  );
  header.querySelector(".eyebrow").textContent = "STORAGE / 数据存储位置";

  const statusPanel = rsiPanel(
    "当前存储状态",
    "平台源码与用户数据已分离。以下路径仅用于存放用户资产、测试记录与缓存，绝不写入源码仓库。",
  );
  const badgeText = !data.storage_configured
    ? "尚未持久化默认路径"
    : data.active_disk?.low_space || data.configured_disk?.low_space
      ? "磁盘空间偏低"
      : "已配置独立目录";
  const badgeKind = !data.storage_configured
    ? "warning"
    : data.active_disk?.low_space || data.configured_disk?.low_space
      ? "warning"
      : "success";
  statusPanel.querySelector(".rsi-section-head").append(rsiBadge(badgeText, badgeKind));

  const cards = el("div", undefined, "model-cards");

  const activeCard = el("article", undefined, "model-card");
  const activeHead = el("div", undefined, "model-card-head");
  activeHead.append(
    el("h3", "当前生效的数据目录"),
    rsiBadge(data.env_data_dir ? "环境变量覆盖" : data.storage_configured ? "已配置" : "仅本次参数", data.active_disk?.low_space ? "warning" : "neutral"),
  );
  activeCard.append(
    activeHead,
    el("p", data.active_data_dir || "未指定", "model-name mono"),
    el("p", formatDiskLine(data.active_disk), data.active_disk?.low_space ? "error" : "muted"),
    el("p", "存放：Agent 源与 Release、模型配置、实验记录、运行日志、RSI 档案、下载的数据集", "muted"),
  );
  cards.append(activeCard);

  const cacheCard = el("article", undefined, "model-card");
  const cacheHead = el("div", undefined, "model-card-head");
  cacheHead.append(
    el("h3", "主机共享缓存目录"),
    rsiBadge(data.configured_cache_dir || data.env_cache_dir ? "自定义" : "默认位置", data.cache_disk?.low_space ? "warning" : "neutral"),
  );
  cacheCard.append(
    cacheHead,
    el("p", data.effective_cache_dir || "未指定", "model-name mono"),
    el("p", formatDiskLine(data.cache_disk), data.cache_disk?.low_space ? "error" : "muted"),
    el("p", `全局配置文件：${data.config_file}`, "muted"),
  );
  cards.append(cacheCard);

  statusPanel.append(cards);

  if (data.needs_restart) {
    const noticeBox = el("div", undefined, "landing-warning");
    noticeBox.append(
      el(
        "p",
        `已保存新的默认数据目录（${data.configured_data_dir}），与当前正在运行的工作区不同。请重启服务（省略 --data-dir）以切换到新目录；如需把现有数据复制过去，可先运行：`,
      ),
      el(
        "p",
        `agent-harness-eval migrate-data --from "${data.active_data_dir}" --to "${data.configured_data_dir}" --apply`,
        "mono",
      ),
    );
    statusPanel.append(noticeBox);
  }

  const formPanel = rsiPanel(
    "修改全局保存位置",
    "配置会保存到轻量级的 config.json 中，后续直接运行 CLI / Web 服务时自动生效，禁止指向平台源码仓库内部。",
  );
  const form = el("form", undefined, "model-bindings-form");
  const grid = el("div", undefined, "model-bindings-grid");

  const dataInput = el("input");
  dataInput.type = "text";
  dataInput.required = true;
  dataInput.placeholder = data.platform === "win32" ? "例如：D:\\ahe-data" : "例如：/data/agent-harness-eval";
  dataInput.value = data.configured_data_dir || data.active_data_dir || "";

  const cacheInput = el("input");
  cacheInput.type = "text";
  cacheInput.placeholder = data.platform === "win32" ? "留空则使用默认目录；例如：D:\\ahe-cache" : "留空则使用默认目录；例如：/data/ahe-cache";
  cacheInput.value = data.configured_cache_dir || "";

  grid.append(
    rsiField(
      "用户数据目录 (data_dir)",
      dataInput,
      "请填写绝对路径并优先选择大容量数据盘（如 Windows D:/E: 盘或 Linux /data 挂载盘）。",
    ),
    rsiField(
      "主机共享缓存目录 (cache_dir，可选)",
      cacheInput,
      "用于存放跨工作区共享的主机资源账本与官方复评队列；留空则恢复默认缓存目录。",
    ),
  );

  const error = el("p", undefined, "error");
  error.setAttribute("role", "alert");
  const saveBtn = rsiButton("保存存储设置", null, true);
  saveBtn.type = "submit";
  form.append(grid, error, saveBtn);
  formPanel.append(form);

  form.onsubmit = async (event) => {
    event.preventDefault();
    saveBtn.disabled = true;
    error.textContent = "";
    try {
      const updated = await api("/api/settings/storage", {
        method: "PUT",
        body: JSON.stringify({
          data_dir: dataInput.value.trim(),
          cache_dir: cacheInput.value.trim() || null,
        }),
      });
      if (epoch === token) {
        await renderStorage(token);
        notice(
          updated.needs_restart
            ? "存储位置已保存到全局配置，重启服务后切换到新目录。"
            : "存储位置已保存到全局配置。",
        );
      }
    } catch (err) {
      error.textContent = err.message;
    } finally {
      saveBtn.disabled = false;
    }
  };

  const dockerPanel = rsiPanel(
    "关于 Docker 镜像存储空间的说明",
    "测评过程中下载的基准任务 Docker 镜像由 Docker Engine / Docker Desktop 独立管理（Linux 默认在 /var/lib/docker，Windows Docker Desktop 默认在 C 盘 WSL 虚拟磁盘）。建议在运行大型基准前，也在 Docker 设置中确认镜像存储盘剩余空间充足。",
  );

  shell.append(header, statusPanel, formPanel, dockerPanel);
  view.replaceChildren(shell);
}
