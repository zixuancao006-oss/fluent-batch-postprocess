#include "udf.h"
/* UDS-0: secondary stream origin. Effective Gamma in kg/(m s).
   Sc and Sct are model assumptions. No source or feedback. */
#define SC_AIR 0.70
#define SC_T_AIR 0.70
DEFINE_DIFFUSIVITY(secondary_gamma,c,t,i)
{
    return C_MU_L(c,t)/SC_AIR + C_MU_T(c,t)/SC_T_AIR;
}
