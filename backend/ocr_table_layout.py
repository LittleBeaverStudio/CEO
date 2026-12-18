"""使用扫描表格横线和表头坐标恢复行列，保留 OCR 未输出的空单元格。"""
from __future__ import annotations
from bisect import bisect_right
from collections import defaultdict
import re


def format_ocr(result,image,horizontal_lines=None):
    boxes=[]
    for box,value,*_ in result or []:
        xs,ys=[p[0] for p in box],[p[1] for p in box]
        boxes.append({'y':sum(ys)/len(ys),'x':min(xs),'center':(min(xs)+max(xs))/2,'height':max(ys)-min(ys),'value':str(value)})
    groups=[]
    for cell in sorted(boxes,key=lambda c:(c['y'],c['x'])):
        if groups and abs(cell['y']-groups[-1]['y'])<=max(7,min(cell['height'],groups[-1]['height'])*.5):
            groups[-1]['cells'].append(cell)
        else:groups.append({'y':cell['y'],'height':cell['height'],'cells':[cell]})
    if horizontal_lines is None:
        import cv2
        import numpy as np
        gray=cv2.cvtColor(np.asarray(image),cv2.COLOR_RGB2GRAY)
        mask=cv2.adaptiveThreshold(gray,255,cv2.ADAPTIVE_THRESH_GAUSSIAN_C,cv2.THRESH_BINARY_INV,31,15)
        lines=cv2.morphologyEx(mask,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(max(50,image.width//5),1)))
        hits=np.flatnonzero(np.count_nonzero(lines,axis=1)>image.width*.3)
        bands=[]
        for y in hits:
            if bands and y-bands[-1][-1]<=3:bands[-1].append(int(y))
            else:bands.append([int(y)])
        horizontal_lines=[sum(b)/len(b) for b in bands]
    regions=[]
    for group in groups:
        cells=sorted(group['cells'],key=lambda c:c['x'])
        labels=[re.sub(r'\s','',c['value']) for c in cells]
        names={'产品名称','物料名称','商品名称','品名','服务名称','服务项目','项目名称','服务内容','货物名称'}
        if not any(t in names for t in labels) or len(cells)<3:continue
        index=bisect_right(horizontal_lines,group['y'])-1
        if index<0 or index+2>=len(horizontal_lines):continue
        header_top,header_bottom=horizontal_lines[index:index+2]
        if not header_top<group['y']<header_bottom:continue
        end=index+1
        limit=max(100,(header_bottom-header_top)*2.6)
        while end+1<len(horizontal_lines) and horizontal_lines[end+1]-horizontal_lines[end]<=limit:
            end+=1
        if end==index+1:continue
        regions.append({'bounds':horizontal_lines[index+1:end+1],'cells':cells,'header_y':group['y']})
    assigned=set();structured=[]
    for region in regions:
        rows=defaultdict(list);bounds=region['bounds'];anchors=[c['center'] for c in region['cells']]
        for i,cell in enumerate(boxes):
            if i in assigned or not bounds[0]<cell['y']<bounds[-1]:continue
            row=bisect_right(bounds,cell['y'])-1
            rows[row].append(cell);assigned.add(i)
        for row,cells in rows.items():
            slots=[[] for _ in anchors]
            for cell in cells:
                column=min(range(len(anchors)),key=lambda c:abs(anchors[c]-cell['center']))
                slots[column].append(cell)
            values=[''.join(c['value'] for c in sorted(slot,key=lambda c:(c['y'],c['x']))) for slot in slots]
            structured.append(((bounds[row]+bounds[row+1])/2,'\t'.join(values)))
    unassigned_ids={id(boxes[i]) for i in range(len(boxes)) if i not in assigned}
    for group in groups:
        cells=[c for c in group['cells'] if id(c) in unassigned_ids]
        if cells:structured.append((group['y'],'\t'.join(c['value'] for c in sorted(cells,key=lambda c:c['x']))))
    return '\n'.join(text for _,text in sorted(structured,key=lambda row:row[0]))
