"""ERes2NetV2 runtime v2 — corrected forward semantics (2026-11-08).

Version marker: eres2netv2-local-v2-official-forward.

v1 (config/patch11_eres2net_runtime.py, kept UNCHANGED for historical reproduction)
carried the RAW scale-branch split into the next branch accumulation. The official
3D-Speaker / ModelScope implementation carries the PREVIOUS BRANCH PROCESSED OUTPUT
(sp = convs[i](sp) -> relu(bns[i](sp)), then sp = sp + spx[i+1] or
fuse_models[i](sp, spx[i+1])). This file fixes exactly that loop in
BasicBlockERes2NetV2.forward and BasicBlockERes2NetV2AFF.forward; everything else
(AFF, TSTP, block structure, defaults, strict checkpoint loading) is byte-identical
to v1 and was verified layer-by-layer against the official ModelScope pipeline on
2026-11-08. Historical embeddings (including production S0 prototypes) were produced
with v1 and must be regenerated with this file before any official-ERes claim.
"""

import math

import torch
from torch import nn
from torch.nn import functional as F


class ReLU(nn.Hardtanh):
    def __init__(self, inplace=False):
        super().__init__(0, 20, inplace)


class AFF(nn.Module):
    def __init__(self, channels=64, r=4):
        super().__init__()
        inter = int(channels // r)
        self.local_att = nn.Sequential(
            nn.Conv2d(channels * 2, inter, kernel_size=1),
            nn.BatchNorm2d(inter),
            nn.SiLU(inplace=True),
            nn.Conv2d(inter, channels, kernel_size=1),
            nn.BatchNorm2d(channels),
        )

    def forward(self, x, ds_y):
        att = 1.0 + torch.tanh(self.local_att(torch.cat((x, ds_y), dim=1)))
        return x * att + ds_y * (2.0 - att)


class BasicBlockERes2NetV2(nn.Module):
    def __init__(self, in_planes, planes, stride=1, baseWidth=26, scale=2, expansion=2):
        super().__init__()
        width = int(math.floor(planes * (baseWidth / 64.0)))
        self.conv1 = nn.Conv2d(in_planes, width * scale, kernel_size=1, stride=stride, bias=False)
        self.bn1 = nn.BatchNorm2d(width * scale)
        self.nums = scale
        self.expansion = expansion
        self.convs = nn.ModuleList([nn.Conv2d(width, width, kernel_size=3, padding=1, bias=False)
                                    for _ in range(scale)])
        self.bns = nn.ModuleList([nn.BatchNorm2d(width) for _ in range(scale)])
        self.relu = ReLU(inplace=True)
        self.conv3 = nn.Conv2d(width * scale, planes * expansion, kernel_size=1, bias=False)
        self.bn3 = nn.BatchNorm2d(planes * expansion)
        self.shortcut = nn.Sequential()
        if stride != 1 or in_planes != expansion * planes:
            self.shortcut = nn.Sequential(
                nn.Conv2d(in_planes, expansion * planes, kernel_size=1, stride=stride, bias=False),
                nn.BatchNorm2d(expansion * planes),
            )
        self.stride = stride
        self.width = width
        self.scale = scale

    def forward(self, x):
        residual = self.shortcut(x)
        parts = torch.split(self.relu(self.bn1(self.conv1(x))), self.width, 1)
        out = None
        sp = None
        for i in range(self.nums):
            # official semantics: carry the previous branch PROCESSED output
            sp = parts[i] if i == 0 else sp + parts[i]
            sp = self.relu(self.bns[i](self.convs[i](sp)))
            out = sp if out is None else torch.cat((out, sp), 1)
        return self.relu(self.bn3(self.conv3(out)) + residual)


class BasicBlockERes2NetV2AFF(BasicBlockERes2NetV2):
    def __init__(self, in_planes, planes, stride=1, baseWidth=26, scale=2, expansion=2):
        super().__init__(in_planes, planes, stride, baseWidth, scale, expansion)
        self.fuse_models = nn.ModuleList([AFF(channels=self.width, r=4) for _ in range(scale - 1)])

    def forward(self, x):
        residual = self.shortcut(x)
        parts = torch.split(self.relu(self.bn1(self.conv1(x))), self.width, 1)
        out = None
        sp = None
        for i in range(self.nums):
            # official semantics: carry the previous branch PROCESSED output
            sp = parts[i] if i == 0 else self.fuse_models[i - 1](sp, parts[i])
            sp = self.relu(self.bns[i](self.convs[i](sp)))
            out = sp if out is None else torch.cat((out, sp), 1)
        return self.relu(self.bn3(self.conv3(out)) + residual)


class TSTP(nn.Module):
    def forward(self, x):
        mean = x.mean(dim=-1).flatten(start_dim=1)
        std = torch.sqrt(torch.var(x, dim=-1) + 1e-8).flatten(start_dim=1)
        return torch.cat((mean, std), 1)


class ERes2NetV2(nn.Module):
    def __init__(self, feat_dim=80, embedding_size=192, m_channels=64,
                 baseWidth=26, scale=2, expansion=2, num_blocks=(3, 4, 6, 3),
                 pooling_func='TSTP', two_emb_layer=False):
        super().__init__()
        self.in_planes = m_channels
        self.stats_dim = int(feat_dim / 8) * m_channels * 8
        self.expansion = expansion
        self.baseWidth = baseWidth
        self.scale = scale
        self.two_emb_layer = two_emb_layer
        self.conv1 = nn.Conv2d(1, m_channels, kernel_size=3, stride=1, padding=1, bias=False)
        self.bn1 = nn.BatchNorm2d(m_channels)
        self.layer1 = self._make_layer(BasicBlockERes2NetV2, m_channels, num_blocks[0], 1)
        self.layer2 = self._make_layer(BasicBlockERes2NetV2, m_channels * 2, num_blocks[1], 2)
        self.layer3 = self._make_layer(BasicBlockERes2NetV2AFF, m_channels * 4, num_blocks[2], 2)
        self.layer4 = self._make_layer(BasicBlockERes2NetV2AFF, m_channels * 8, num_blocks[3], 2)
        self.layer3_ds = nn.Conv2d(m_channels * 4 * expansion, m_channels * 8 * expansion,
                                   kernel_size=3, padding=1, stride=2, bias=False)
        self.fuse34 = AFF(channels=m_channels * 8 * expansion, r=4)
        self.n_stats = 1 if pooling_func in ('TAP', 'TSDP') else 2
        self.pool = TSTP()
        self.seg_1 = nn.Linear(self.stats_dim * expansion * self.n_stats, embedding_size)
        if two_emb_layer:
            self.seg_bn_1 = nn.BatchNorm1d(embedding_size, affine=False)
            self.seg_2 = nn.Linear(embedding_size, embedding_size)
        else:
            self.seg_bn_1 = nn.Identity()
            self.seg_2 = nn.Identity()

    def _make_layer(self, block, planes, num_blocks, stride):
        layers = []
        for current_stride in [stride] + [1] * (num_blocks - 1):
            layers.append(block(self.in_planes, planes, current_stride,
                                baseWidth=self.baseWidth, scale=self.scale,
                                expansion=self.expansion))
            self.in_planes = planes * self.expansion
        return nn.Sequential(*layers)

    def forward(self, x):
        x = x.permute(0, 2, 1).unsqueeze(1)
        out = F.relu(self.bn1(self.conv1(x)))
        out1 = self.layer1(out)
        out2 = self.layer2(out1)
        out3 = self.layer3(out2)
        out4 = self.layer4(out3)
        out3_ds = self.layer3_ds(out3)
        fused = self.fuse34(out4, out3_ds)
        embed = self.seg_1(self.pool(fused))
        if self.two_emb_layer:
            return self.seg_2(self.seg_bn_1(F.relu(embed)))
        return embed
