- diagram-design 2.6.192（MIT，Copyright (c) 2025 Cathryn Lavery）：连线穿框、标签压线、节点重叠、贴边端点等几何检查思路
  （`scripts/verify_geometry.py`），按字符而非按文种计宽的原则与 12px 汉字下限（`references/style-guide.md`），
  瀑布图“对账、桥接、零值不画”与桑基图“单一比例、带宽守恒、两端水平进出”的规则（`type-waterfall.md`、`type-sankey.md`），
  留给对应排版模块实现。
- FigGenie c136a6a（MIT，Copyright (c) 2026 Sleepy Avacado）：用字体文件前进宽量字、按字体名解析系统字体的思路（`scripts/measure_text.py`、`_svgkit.py`）。
  未引入 `_texkit.py`。

两者的 MIT 许可全文：

```
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
