import { forwardRef } from 'react';
import * as echarts from 'echarts/core';
import {
  BarChart,
  CandlestickChart,
  LineChart,
  RadarChart,
  ScatterChart,
} from 'echarts/charts';
import {
  AxisPointerComponent,
  DataZoomInsideComponent,
  GridComponent,
  LegendPlainComponent,
  MarkAreaComponent,
  MarkLineComponent,
  RadarComponent,
  TooltipComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import ReactEChartsCore from 'echarts-for-react/lib/core';
import type { EChartsReactProps } from 'echarts-for-react/lib/types';

// 按需注册项目实际用到的图表、组件与 Canvas 渲染器，避免打包整包 ECharts
echarts.use([
  LineChart,
  BarChart,
  CandlestickChart,
  RadarChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  LegendPlainComponent,
  DataZoomInsideComponent,
  AxisPointerComponent,
  MarkLineComponent,
  MarkAreaComponent,
  RadarComponent,
  CanvasRenderer,
]);

export type ChartProps = Omit<EChartsReactProps, 'echarts'>;

const Chart = forwardRef<ReactEChartsCore, ChartProps>(function Chart(props, ref) {
  return <ReactEChartsCore ref={ref} echarts={echarts} {...props} />;
});

export default Chart;
