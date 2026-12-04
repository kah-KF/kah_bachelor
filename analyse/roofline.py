import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
plt.rcParams.update({"font.family":"DejaVu Sans","font.size":11})
ink="#191919"; ink2="#666666"; blue="#257de0"; grid="#e5e5e5"
bw=1.0; peak=4.0; knee=peak/bw
x=np.logspace(np.log2(0.125),np.log2(64),400,base=2)
y=np.minimum(peak,bw*x)
fig,ax=plt.subplots(figsize=(7.2,4.4),dpi=200)
ax.set_xscale("log",base=2); ax.set_yscale("log",base=2)
ax.axvspan(0.125,knee,color="#f2f2f2",zorder=0)
ax.plot(x,y,color=blue,lw=2.2,solid_capstyle="round",zorder=3)
# knee
ax.axvline(knee,color=ink2,lw=1,ls="--",zorder=2)
ax.plot([knee],[peak],"o",ms=7,color=blue,mec="white",mew=2,zorder=4)
ax.annotate("Knekkpunkt",xy=(knee,peak),xytext=(knee*1.25,peak*0.62),color=ink,fontsize=10)
# example point at intensity 1
ax.axvline(1,color=ink2,lw=1,ls=":",zorder=2)
ax.plot([1],[bw*1],"o",ms=7,color=ink,mec="white",mew=2,zorder=4)
ax.annotate("≈ 1 operasjon per byte",xy=(1,1),xytext=(1.1,0.68),color=ink,fontsize=10)
# segment labels
ax.text(0.14,1.25,"Grense satt av minnebåndbredden\n(båndbredde × intensitet)",color=blue,fontsize=10,ha="left",va="bottom")
ax.text(12,peak*1.12,"Grense satt av regnekraften",color=blue,fontsize=10,ha="center",va="bottom")
# regions
ax.text(0.17,peak*2.2,"Minnebundet",color=ink,fontsize=11,fontweight="bold",va="top")
ax.text(knee*1.25,peak*2.2,"Regnebundet",color=ink,fontsize=11,fontweight="bold",va="top")
ax.set_xlim(0.125,64); ax.set_ylim(0.1,peak*2.6)
ax.set_xticks([0.125,0.25,0.5,1,2,4,8,16,32,64]); ax.set_xticklabels(["1/8","1/4","1/2","1","2","4","8","16","32","64"])
ax.set_yticks([])
ax.set_xlabel("Aritmetisk intensitet (operasjoner per byte)",color=ink)
ax.set_ylabel("Oppnåelig ytelse (operasjoner per sekund)",color=ink)
for s in ["top","right"]: ax.spines[s].set_visible(False)
for s in ["left","bottom"]: ax.spines[s].set_color(ink2)
ax.tick_params(colors=ink2)
ax.grid(axis="x",color=grid,lw=0.8,zorder=1)
fig.tight_layout()
fig.savefig("figur_roofline.png",facecolor="white")
