const root = document.querySelector("#app");
const dialog = document.querySelector("#editor");
const labels = {
  draft: "草稿",
  confirmed: "待发货",
  shipped: "已发货",
  completed: "已完成",
  cancelled: "已取消",
  create: "创建",
  edit: "修改",
  confirm: "确认",
  cancel: "取消",
  ship: "发货",
  complete: "完成",
};
const roleNames = { sales: "订单人员", warehouse: "仓库人员", admin: "管理员" };
const errors = {
  AUTHENTICATION_REQUIRED: "请重新登录",
  INVALID_CREDENTIALS: "账号或密码错误",
  FORBIDDEN: "当前账号没有操作权限",
  STALE_REVISION: "订单已被更新，请刷新后重新操作",
  INVALID_TRANSITION: "当前状态不允许该操作",
  INSUFFICIENT_STOCK: "可用库存不足，整单确认失败",
  INVALID_SHIPPING: "请填写承运商及 6–32 位字母数字物流单号",
  DUPLICATE_PRODUCT: "同一商品不能重复，请合并数量",
  INVALID_CUSTOMER: "请选择有效客户",
  INVALID_ITEM: "商品或数量无效",
  DRAFT_REQUIRED: "仅草稿订单可修改",
  STOCK_BELOW_RESERVED: "现存库存不能低于已占用库存",
  REFERENCED_OBJECT: "已被订单引用，请使用停用",
  STATE_INTEGRITY_REJECTED: "业务数据约束拒绝了该操作",
  ORDER_NOT_FOUND: "订单不存在",
  IDEMPOTENCY_KEY_REUSED: "请求编号已使用，请重新打开操作窗口",
};
let identity = null,
  tab = "orders",
  namespace = "demo",
  catalog = { products: [], customers: [] },
  orders = [],
  total = 0,
  page = 1,
  selected = null,
  filters = { number: "", state: "", customer: "" },
  requestGeneration = 0,
  build = null;
const actionKeys = new Map();
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const money = (value) => "¥" + (value / 100).toFixed(2);
const icon = (name) => `<img src="/static/icons/${name}.svg" alt="">`;
const can = (name) => identity.permissions.includes(name);
const badge = (state) =>
  `<span class="badge ${esc(state)}">${esc(labels[state] || state)}</span>`;
const date = (value) =>
  new Date(value).toLocaleString("zh-CN", { hour12: false });
const opt = (value, text, chosen) =>
  `<option value="${esc(value)}" ${String(value) === String(chosen) ? "selected" : ""}>${esc(text)}</option>`;
function labelControls(container) {
  container.querySelectorAll("label").forEach((label) => {
    const field = label.querySelector("select,input");
    if (field)
      field.setAttribute(
        "aria-label",
        [...label.childNodes]
          .filter((n) => n.nodeType === Node.TEXT_NODE)
          .map((n) => n.textContent)
          .join("")
          .trim(),
      );
  });
}
async function api(path, method = "GET", body) {
  const response = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 && identity) {
      identity = null;
      dialog.close();
      loginView();
    }
    throw new Error(
      errors[data.detail] ||
        (Array.isArray(data.detail)
          ? "字段格式不正确，请检查输入"
          : data.detail || "请求失败"),
    );
  }
  return data;
}
function notify(message) {
  document.querySelector("#notification").textContent = message;
}
function loginView(message = "") {
  root.innerHTML = `<main class="login"><div class="brand">${icon("package")}订单工作台</div><h1>账号登录</h1><form id="login"><label>账号<input name="username" autocomplete="username" required></label><label>密码<input name="password" type="password" autocomplete="current-password" required></label><div class="error" role="alert">${esc(message)}</div><button class="primary" type="submit">登录</button></form></main>`;
  root.querySelector("form").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button");
    button.disabled = true;
    const data = Object.fromEntries(new FormData(event.currentTarget));
    try {
      await api("/api/login", "POST", data);
      identity = await api("/api/me");
      await load();
    } catch (error) {
      loginView(error.message);
    }
  };
}
async function load() {
  const generation = ++requestGeneration;
  try {
    const [newCatalog, newOrders] = await Promise.all([
      api(`/api/catalog?namespace=${encodeURIComponent(namespace)}`),
      api(
        "/api/orders?" +
          new URLSearchParams({ namespace, page, size: 10, ...filters }),
      ),
    ]);
    if (generation !== requestGeneration) return;
    catalog = newCatalog;
    orders = newOrders.items;
    total = newOrders.total;
    if (selected)
      selected = await api(`/api/orders/${encodeURIComponent(selected.id)}`);
    if (generation !== requestGeneration) return;
    render();
  } catch (error) {
    notify(error.message);
  }
}
function render() {
  root.innerHTML = `<header><div class="brand">${icon("package")}订单工作台</div><div class="identity"><span data-testid="identity">${esc(identity.username)}</span><span class="muted" data-testid="role">${esc(roleNames[identity.role] || identity.role)}</span><button class="icon" id="logout" title="退出登录" aria-label="退出登录">${icon("log-out")}</button></div></header><main class="shell"><nav aria-label="业务导航">${[
    ["orders", "订单"],
    ["inventory", "库存"],
    ...(can("maintain")
      ? [
          ["customers", "客户"],
          ["users", "账号"],
        ]
      : []),
  ]
    .map(
      ([key, name]) =>
        `<button data-tab="${key}" class="${tab === key ? "active" : ""}">${name}</button>`,
    )
    .join(
      "",
    )}</nav><div class="page-heading"><h1>${{ orders: "订单管理", inventory: "库存台账", customers: "客户管理", users: "账号管理" }[tab]}</h1><div class="scope"><label for="namespace">数据空间</label><input id="namespace" value="${esc(namespace)}" aria-label="数据空间" pattern="[a-zA-Z0-9_-]{1,64}"><button class="icon" id="refresh" title="刷新" aria-label="刷新">${icon("refresh-cw")}</button>${tab === "orders" && can("create") ? `<button class="primary" id="create">${icon("plus")}新建订单</button>` : ""}</div></div><section id="content">${tab === "orders" ? orderView() : tab === "inventory" ? inventoryView() : tab === "customers" ? customerView() : ""}</section><footer class="footer"><span>订单工作台 · 本地演示环境</span><span>${build ? `构建 ${esc(build.build_id.slice(0, 12))} · 数据版本 ${esc(build.data_generation)}` : ""}</span></footer></main>`;
  labelControls(root);
  root.querySelector("#logout").onclick = async () => {
    try {
      await api("/api/logout", "POST");
      identity = null;
      selected = null;
      notify("");
      loginView();
    } catch (e) {
      notify(e.message);
    }
  };
  root.querySelectorAll("[data-tab]").forEach(
    (b) =>
      (b.onclick = () => {
        tab = b.dataset.tab;
        render();
      }),
  );
  root.querySelector("#refresh").onclick = async () => {
    const input = root.querySelector("#namespace");
    if (!input.checkValidity()) {
      input.reportValidity();
      return;
    }
    namespace = input.value;
    selected = null;
    page = 1;
    await load();
  };
  if (tab === "orders") bindOrders();
  if (tab === "inventory")
    root
      .querySelectorAll("[data-product]")
      .forEach((b) => (b.onclick = () => productForm(b.dataset.product)));
  if (tab === "customers")
    root
      .querySelectorAll("[data-customer]")
      .forEach((b) => (b.onclick = () => customerForm(b.dataset.customer)));
  if (tab === "users") usersView();
}
function orderView() {
  return `<form id="filters" class="toolbar"><label>订单编号<input name="number" placeholder="精确查询" value="${esc(filters.number)}"></label><label>订单状态<select name="state">${opt("", "全部状态", filters.state)}${["draft", "confirmed", "shipped", "completed", "cancelled"].map((s) => opt(s, labels[s], filters.state)).join("")}</select></label><label>客户<select name="customer">${opt("", "全部客户", filters.customer)}${catalog.customers.map((c) => opt(c.id, c.name, filters.customer)).join("")}</select></label><div class="commands"><button type="submit">查询</button><button type="button" id="clear">重置</button></div></form><div class="table-wrap"><table><thead><tr><th>订单编号</th><th>客户</th><th>状态</th><th>订单金额</th><th>创建时间</th><th>修订</th></tr></thead><tbody>${orders.length ? orders.map((o) => `<tr><td class="number"><button class="link" data-order="${esc(o.id)}">${esc(o.number)}</button></td><td>${esc(o.customer_name)}</td><td>${badge(o.state)}</td><td>${money(o.total)}</td><td>${esc(date(o.created_at))}</td><td>v${o.revision}</td></tr>`).join("") : '<tr><td colspan="6" class="empty">暂无符合条件的订单</td></tr>'}</tbody></table></div><div class="pagination"><span>共 ${total} 条订单</span><div class="commands"><button class="icon" id="prev" aria-label="上一页" title="上一页" ${page === 1 ? "disabled" : ""}>${icon("chevron-left")}</button><span>第 ${page} / ${Math.max(1, Math.ceil(total / 10))} 页</span><button class="icon" id="next" aria-label="下一页" title="下一页" ${page * 10 >= total ? "disabled" : ""}>${icon("chevron-right")}</button></div></div>${selected ? detailView() : ""}`;
}
function detailView() {
  const o = selected;
  const actions = [
    ["edit", o.state === "draft"],
    ["confirm", o.state === "draft"],
    ["cancel", ["draft", "confirmed"].includes(o.state)],
    ["ship", o.state === "confirmed"],
    ["complete", o.state === "shipped"],
  ].filter(([a, allowed]) => allowed && can(a));
  return `<section class="detail" aria-label="订单详情"><div class="detail-heading"><h2>订单详情 ${badge(o.state)}</h2><div class="commands">${actions.map(([a]) => `<button data-action="${a}" class="${a === "cancel" ? "danger" : a === "edit" ? "" : "primary"}">${a === "edit" ? "修改草稿" : a === "confirm" ? "确认订单" : a === "cancel" ? "取消订单" : a === "ship" ? "发货" : "确认完成"}</button>`).join("")}<button class="icon" id="close-detail" aria-label="关闭详情" title="关闭详情">${icon("x")}</button></div></div><div class="metadata"><div><span>订单编号</span><strong>${esc(o.number)}</strong></div><div><span>客户</span><strong>${esc(o.customer_name)}</strong></div><div><span>订单金额</span><strong data-testid="order-total">${money(o.total)}</strong></div><div><span>修订号</span><strong>v${o.revision}</strong></div>${o.tracking ? `<div><span>承运商</span><strong>${esc(o.carrier)}</strong></div><div><span>物流单号</span><strong>${esc(o.tracking)}</strong></div>` : ""}</div><div class="table-wrap"><table><thead><tr><th>商品</th><th>数量</th><th>单价</th><th>小计</th></tr></thead><tbody>${o.lines.map((l) => `<tr><td>${esc(l.product_name)}</td><td>${l.quantity}</td><td>${money(l.price)}</td><td>${money(l.quantity * l.price)}</td></tr>`).join("")}</tbody></table></div><h3 class="detail">操作记录</h3><ol class="audit">${o.audit.map((a) => `<li><time>${esc(date(a.at))}</time><strong>${esc(labels[a.action] || a.action)}</strong><span>${esc(a.actor)}</span><span>${esc(labels[a.before_state] || "新建")} → ${esc(labels[a.after_state])}</span><span class="muted">${a.origin === "preparation" ? "准备数据" : "业务操作"}</span></li>`).join("")}</ol></section>`;
}
function bindOrders() {
  root.querySelector("#create")?.addEventListener("click", () => orderForm());
  root.querySelector("#filters").onsubmit = async (e) => {
    e.preventDefault();
    filters = Object.fromEntries(new FormData(e.currentTarget));
    page = 1;
    selected = null;
    await load();
  };
  root.querySelector("#clear").onclick = async () => {
    filters = { number: "", state: "", customer: "" };
    page = 1;
    selected = null;
    await load();
  };
  root.querySelector("#prev").onclick = () => {
    page--;
    load();
  };
  root.querySelector("#next").onclick = () => {
    page++;
    load();
  };
  root.querySelectorAll("[data-order]").forEach(
    (b) =>
      (b.onclick = async () => {
        try {
          selected = await api("/api/orders/" + b.dataset.order);
          render();
          root.querySelector(".detail").scrollIntoView({ block: "start" });
        } catch (e) {
          selected = null;
          render();
          notify(e.message);
        }
      }),
  );
  root.querySelector("#close-detail")?.addEventListener("click", () => {
    selected = null;
    render();
  });
  root
    .querySelectorAll("[data-action]")
    .forEach(
      (b) =>
        (b.onclick = () =>
          b.dataset.action === "edit"
            ? orderForm(selected)
            : actionForm(b.dataset.action)),
    );
}
function modal(title, body, submit, onSave) {
  notify("");
  dialog.innerHTML = `<h2>${esc(title)}</h2><form>${body}<div class="error" role="alert"></div><div class="form-footer"><button type="button" id="dismiss">返回</button><button type="submit" class="primary">${esc(submit)}</button></div></form>`;
  labelControls(dialog);
  dialog.querySelector("#dismiss").onclick = () => dialog.close();
  dialog.querySelector("form").onsubmit = async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("[type=submit]");
    button.disabled = true;
    try {
      await onSave(new FormData(event.currentTarget));
      dialog.close();
      notify("操作成功");
      if (identity) await load();
    } catch (e) {
      dialog.querySelector(".error").textContent = e.message;
    } finally {
      button.disabled = false;
    }
  };
  dialog.showModal();
}
function orderForm(order) {
  const key = crypto.randomUUID();
  modal(
    order ? "修改草稿" : "新建订单",
    `<label>客户<select name="customer_id" required>${opt("", "请选择客户", order?.customer_id)}${catalog.customers
      .filter((c) => c.active)
      .map((c) => opt(c.id, c.name, order?.customer_id))
      .join(
        "",
      )}</select></label><div><h3>商品明细</h3><div id="lines"></div><button id="add-line" type="button">${icon("plus")}添加商品</button></div>`,
    order ? "保存修改" : "保存草稿",
    async (form) => {
      const rows = [...dialog.querySelectorAll(".line-row")].map((row) => ({
        product_id: row.querySelector("select").value,
        quantity: Number(row.querySelector("input").value),
      }));
      const body = {
        customer_id: form.get("customer_id"),
        lines: rows,
        request_key: key,
        ...(order ? { revision: order.revision } : { namespace }),
      };
      selected = await api(
        "/api/orders" + (order ? "/" + order.id : ""),
        order ? "PUT" : "POST",
        body,
      );
    },
  );
  function add(line = {}) {
    const row = document.createElement("div");
    row.className = "line-row";
    row.innerHTML = `<label>商品<select required>${opt("", "请选择商品", line.product_id)}${catalog.products
      .filter((p) => p.active)
      .map((p) => opt(p.id, `${p.name} · ${money(p.price)}`, line.product_id))
      .join(
        "",
      )}</select></label><label>数量<input type="number" min="1" max="999" step="1" value="${line.quantity || 1}" required></label><button class="icon" type="button" title="移除商品" aria-label="移除商品">${icon("x")}</button>`;
    row.querySelector("button").onclick = () => row.remove();
    dialog.querySelector("#lines").append(row);
  }
  function appendLine(line) {
    add(line);
    labelControls(dialog);
  }
  (order?.lines || [{}]).forEach(appendLine);
  dialog.querySelector("#add-line").onclick = () => appendLine({});
}
function actionForm(action) {
  const order = selected,
    lookup = `${order.id}:${order.revision}:${action}`;
  if (!actionKeys.has(lookup)) actionKeys.set(lookup, crypto.randomUUID());
  const key = actionKeys.get(lookup);
  modal(
    action === "ship" ? "订单发货" : `${labels[action]}订单`,
    action === "ship"
      ? '<div class="form-grid"><label>承运商<input name="carrier" maxlength="80" required></label><label>物流单号<input name="tracking" pattern="[A-Za-z0-9]{6,32}" minlength="6" maxlength="32" required></label></div>'
      : `<div class="metadata"><div><span>订单编号</span><strong>${esc(order.number)}</strong></div><div><span>当前状态</span><strong>${esc(labels[order.state])}</strong></div></div>`,
    action === "ship" ? "确认发货" : "确认",
    async (form) => {
      selected = await api(`/api/orders/${order.id}/actions`, "POST", {
        action,
        revision: order.revision,
        request_key: key,
        ...Object.fromEntries(form),
      });
    },
  );
}
function inventoryView() {
  return `<div class="table-wrap"><table><thead><tr><th>商品</th><th>单价</th><th>现存</th><th>已占用</th><th>可用</th><th>状态</th>${can("maintain") ? "<th>操作</th>" : ""}</tr></thead><tbody>${catalog.products.map((p) => `<tr><td><div class="product-name">${icon("package")}${esc(p.name)}</div></td><td>${money(p.price)}</td><td>${p.on_hand}</td><td>${p.reserved}</td><td>${p.available}</td><td>${p.active ? "启用" : "停用"}</td>${can("maintain") ? `<td><button data-product="${esc(p.id)}">维护</button></td>` : ""}</tr>`).join("") || '<tr><td colspan="7" class="empty">暂无商品</td></tr>'}</tbody></table></div>`;
}
function productForm(pid) {
  const p = catalog.products.find((p) => p.id === pid);
  modal(
    "维护商品",
    `<h3>${esc(p.name)}</h3><div class="form-grid"><label>单价（分）<input name="price" type="number" min="0" max="1000000000" step="1" value="${p.price}" required></label><label>现存库存<input name="on_hand" type="number" min="0" max="1000000000" step="1" value="${p.on_hand}" required></label></div><label>商品状态<select name="active">${opt("1", "启用", String(p.active))}${opt("0", "停用", String(p.active))}</select></label>`,
    "保存",
    async (f) =>
      api("/api/products/" + pid, "PATCH", {
        price: Number(f.get("price")),
        on_hand: Number(f.get("on_hand")),
        active: f.get("active") === "1",
      }),
  );
}
function customerView() {
  return `<div class="table-wrap"><table><thead><tr><th>客户</th><th>状态</th><th>客户编号</th><th>操作</th></tr></thead><tbody>${catalog.customers.map((c) => `<tr><td>${esc(c.name)}</td><td>${c.active ? "启用" : "停用"}</td><td class="number">${esc(c.id)}</td><td><button data-customer="${esc(c.id)}">维护</button></td></tr>`).join("") || '<tr><td colspan="4" class="empty">暂无客户</td></tr>'}</tbody></table></div>`;
}
function customerForm(cid) {
  const c = catalog.customers.find((c) => c.id === cid);
  modal(
    "维护客户",
    `<h3>${esc(c.name)}</h3><label>客户状态<select name="active">${opt("1", "启用", String(c.active))}${opt("0", "停用", String(c.active))}</select></label>`,
    "保存",
    async (f) =>
      api("/api/customers/" + cid, "PATCH", {
        active: f.get("active") === "1",
      }),
  );
}
async function usersView() {
  try {
    const [users, roles] = await Promise.all([
      api("/api/users"),
      api("/api/roles"),
    ]);
    if (tab !== "users") return;
    root.querySelector("#content").innerHTML =
      `<div class="table-wrap"><table><thead><tr><th>账号</th><th>角色</th><th>状态</th><th>操作</th></tr></thead><tbody>${users.map((u) => `<tr><td>${esc(u.username)}</td><td>${esc(roleNames[u.role] || u.role)}</td><td>${u.active ? "启用" : "停用"}</td><td><button data-user="${esc(u.id)}">维护</button></td></tr>`).join("")}</tbody></table></div>`;
    root.querySelectorAll("[data-user]").forEach(
      (b) =>
        (b.onclick = () => {
          const u = users.find((u) => u.id === b.dataset.user);
          modal(
            "维护账号",
            `<h3>${esc(u.username)}</h3><label>角色<select name="role">${roles.map((r) => opt(r, roleNames[r] || r, u.role)).join("")}</select></label><label>账号状态<select name="active">${opt("1", "启用", String(u.active))}${opt("0", "停用", String(u.active))}</select></label>`,
            "保存",
            async (f) => {
              await api("/api/users/" + u.id, "PATCH", {
                role: f.get("role"),
                active: f.get("active") === "1",
              });
              if (u.id === identity.id) {
                identity = null;
                dialog.close();
                loginView();
              }
            },
          );
        }),
    );
  } catch (e) {
    notify(e.message);
  }
}
(async () => {
  build = await api("/api/build");
  try {
    identity = await api("/api/me");
    await load();
  } catch (_) {
    loginView();
  }
})();
