# Motus-Touch retouch network.
# Backbone: ABPN DetectionUNet (Alibaba DAMO, ModelScope damo/cv_unet_skin-retouching, Apache-2.0),
# copied with changes: one extra output head. Outputs a soft "where to retouch" map m and a correction d;
# retouched = x + m * d, so pixels the network leaves alone stay exactly as they were.
import torch
import torch.nn as nn
import torch.nn.functional as F


class ConvBNActiv(nn.Module):
    def __init__(self, cin, cout, bn=True, sample='none-3', activ='relu', bias=False):
        super().__init__()
        stride = 2 if sample.startswith('down') else 1
        self.conv = nn.Conv2d(cin, cout, 3, stride, 1, bias=bias)
        if bn: self.bn = nn.BatchNorm2d(cout)
        if activ == 'relu': self.activation = nn.ReLU()
        elif activ == 'leaky': self.activation = nn.LeakyReLU(0.2)

    def forward(self, x):
        x = self.conv(x)
        if hasattr(self, 'bn'): x = self.bn(x)
        if hasattr(self, 'activation'): x = self.activation(x)
        return x


class RetouchUNet(nn.Module):
    """Input: 1x3xHxW in [-1, 1], H and W multiples of 64. Output: (retouched in [-1, 1], mask in [0, 1])."""
    def __init__(self):
        super().__init__()
        self.ec_images_1 = ConvBNActiv(3, 64, bn=False, sample='down-3')
        self.ec_images_2 = ConvBNActiv(64, 128, sample='down-3')
        self.ec_images_3 = ConvBNActiv(128, 256, sample='down-3')
        self.ec_images_4 = ConvBNActiv(256, 512, sample='down-3')
        self.ec_images_5 = ConvBNActiv(512, 512, sample='down-3')
        self.ec_images_6 = ConvBNActiv(512, 512, sample='down-3')
        self.dc_images_6 = ConvBNActiv(1024, 512, activ='leaky')
        self.dc_images_5 = ConvBNActiv(1024, 512, activ='leaky')
        self.dc_images_4 = ConvBNActiv(768, 256, activ='leaky')
        self.dc_images_3 = ConvBNActiv(384, 128, activ='leaky')
        self.dc_images_2 = ConvBNActiv(192, 64, activ='leaky')
        self.dc_images_1 = nn.Conv2d(67, 1, 1)          # mask logit (from ABPN's blemish head)
        # correction head: a little more capacity at full resolution to repaint texture
        self.fix = nn.Sequential(nn.Conv2d(67, 64, 3, 1, 1), nn.LeakyReLU(0.2), nn.Conv2d(64, 3, 3, 1, 1))
        nn.init.zeros_(self.fix[2].weight); nn.init.zeros_(self.fix[2].bias)   # starts as "change nothing"

    def forward(self, x):
        e = [x]
        for i in range(1, 7): e.append(getattr(self, f'ec_images_{i}')(e[-1]))
        h = e[6]
        for i in range(6, 1, -1):
            h = F.interpolate(h, scale_factor=2, mode='nearest')
            h = getattr(self, f'dc_images_{i}')(torch.cat((h, e[i - 1]), 1))
        h = torch.cat((F.interpolate(h, scale_factor=2, mode='nearest'), x), 1)
        m = torch.sigmoid(self.dc_images_1(h))
        d = torch.tanh(self.fix(h))
        return (x + m * d).clamp(-1, 1), m


def load_init(model, path):
    sd = torch.load(path, map_location='cpu', weights_only=True)
    missing, unexpected = model.load_state_dict(sd, strict=False)
    assert not unexpected, unexpected
    assert all(k.startswith('fix.') for k in missing), missing
    return model
