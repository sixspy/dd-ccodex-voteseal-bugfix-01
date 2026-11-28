window.VSHistory = {
  data() { return { rows: [], err: "" }; },
  async mounted(){ await this.load(); },
  methods: {
    async load(){ try{ this.rows = await VSApi.timeline(); this.err=""; } catch(e){ this.err=e.message; } },
    fmt(ts){ return ts ? new Date(ts*1000).toLocaleString() : "-"; },
    sealed(r){ return r.kind === "snapshot" ? !!r.sealed : null; },
  },
  template: `
  <div>
    <div class="msg err" v-if="err">{{ err }}</div>
    <div class="panel">
      <h2>议决时间线</h2>
      <div class="timeline">
        <div class="tl-item" v-for="(r,i) in rows" :key="i">
          <div class="tl-dot" :class="r.kind==='snapshot' && !r.sealed ? 'warn' : ''"></div>
          <div class="tl-body">
            <div class="t">{{ fmt(r.created_at) }} · {{ r.kind }} · {{ r.actor }}</div>
            <div>{{ r.action }} → {{ r.target }}</div>
            <div>{{ r.detail }}</div>
            <div v-if="r.kind==='snapshot'">
              <span class="tag" :class="r.sealed ? 'ok' : 'bad'">
                {{ r.sealed ? '已封存 · 冻结时刻齐套' : '未封存 · 缺冻结时刻' }}
              </span>
              <span class="msg"> 冻结时刻 {{ fmt(r.frozen_at) }}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>`
};
