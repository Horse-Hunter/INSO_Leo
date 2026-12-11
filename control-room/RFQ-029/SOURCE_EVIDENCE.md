# Findchips 厂牌字段 · 2026-12-08

使用普通 HTTP 对六个公开搜索入口各读取两次，没有登录、浏览器操作或业务写入。按 `tr[data-mfrpartnumber]` 统计第一份 HTML 返回的报价行。两个响应各自独立统计，不能据此保证站点以后始终返回相同字段或报价。

| 查询 | 两次返回行数 | 带 `data-mfr` 的行数 | 空值／`UNKNOWN` |
|---|---:|---:|---:|
| 18N25 | 56 / 39 | 56 / 39 | 0 / 0 |
| 18N25W-03 | 1 / 2 | 1 / 2 | 0 / 0 |
| 18N25L-TF3-T | 10 / 17 | 10 / 17 | 0 / 0 |
| LM358 | 209 / 179 | 209 / 179 | 7 / 7 |
| 2N3904 | 107 / 105 | 107 / 105 | 2 / 2 |
| UTC | 183 / 189 | 183 / 189 | 4 / 4 |

本组 1,097 行均带厂牌字段，其中 24 行为空、2 行为 `UNKNOWN`。另一次只读提取保留下列 HTML 属性。会话、页面其他内容和购买链接均未留存。

```html
<tr data-mfrpartnumber="18N25W-03" data-mfr="Spectrum Control" data-instock="0" data-price="[[1,&quot;USD&quot;,&quot;263.7800&quot;],[25,&quot;USD&quot;,&quot;258.5000&quot;],[50,&quot;USD&quot;,&quot;250.5900&quot;],[1009,&quot;USD&quot;,&quot;245.3100&quot;]]"></tr>
<tr data-mfrpartnumber="LM358G-SM1-T" data-mfr="Unisonic Technologies Co Ltd"></tr>
<tr data-mfrpartnumber="LM358" data-mfr=""></tr>
<tr data-mfrpartnumber="2N3904" data-mfr="UNKNOWN"></tr>
```

第一次 `18N25` 搜索和一次完整 `18N25W-03` 搜索返回这条 Spectrum Control 无库存结果，其余试次结果会变。未从 Findchips 复核到 UTC 的 `18N25L-TF3-T` 市售报价。UTC 官方器件手册明确列出该订货型号，并在页首将 UTC 与 `Unisonic Technologies Co., Ltd` 并列。公司简介使用 `Unisonic Technologies Company Ltd.`。这些证据支持等值名单，不推定 `Unisonic` 前缀或其他字符串相似即为 UTC。

[18N25W-03](https://www.findchips.com/search/18N25W-03) · [LM358](https://www.findchips.com/search/LM358) · [2N3904](https://www.findchips.com/search/2N3904) · [UTC 器件手册](https://www.unisonic.com.tw/uploadfiles/836/part_no_pdf/18N25-HC.pdf) · [UTC 公司资料](https://en.unisonic.com.tw/list/11_profile.htm)
